# INTERFACES.md

Scope: `claude/`, `copilot/`, `opencode/`, `agy/`, `pi/`, the shared scripts under
`agent-scripts/` that `links.toml` installs into `~/.agent-toolkit/scripts/`, and the
repo-root installer entrypoints those harnesses are provisioned by.

**This file is generated. Do not edit it by hand — your edits will be
overwritten.** Regenerate it after changing any harness script:

```bash
python3 agent-scripts/gen_interfaces.py           # rewrite this file
python3 agent-scripts/gen_interfaces.py --check   # exit 1 if it is stale
```

Everything below is extracted statically, with `ast`, `tomllib`, and a small
frontmatter reader. No harness module is imported and no script is run — these
scripts mutate live state under `~/.claude`, so documenting them must not
execute them. The cost of that choice is that anything invisible to static
analysis is reported as unknown rather than guessed at: `choices=` computed at
runtime, hand-rolled `sys.argv` dispatch, and behaviour that only exists in
prose. Where this file says a detail is not statically visible, read the
source.

"Public" below means exactly one thing: defined at module level without a
leading underscore. That is a naming convention, not a curated API — a helper
that simply was never underscored will appear here.

House style for these interfaces is in `STYLE.md`.

---

## 1. Shared scripts (`agent-scripts/`)

Shared primitives to check before writing a helper: [`cli_common.py`](#agentscriptsclicommonpy) — public functions with their signatures and docstring summaries.

| Module | Purpose |
| --- | --- |
| [`adversarial_review.py`](#agentscriptsadversarialreviewpy) | adversarial_review.py — one-shot adversarial critique of a plan from a non-Claude backend. Single-round by design: the multi-round loop, plan revision, and convergence judgment all require LLM reasoning and live in prose instructions, not here. |
| [`agent_toolkit_paths.py`](#agentscriptsagenttoolkitpathspy) | Single source of truth for toolkit data paths. |
| [`agy_workspace_trust.py`](#agentscriptsagyworkspacetrustpy) | Read-modify-write agy's ``trustedWorkspaces`` list safely. |
| [`analyze_sessions.py`](#agentscriptsanalyzesessionspy) | analyze_sessions.py — multi-harness session analysis tool. |
| [`backlog_claim_lookup.py`](#agentscriptsbacklogclaimlookuppy) | Read-only snapshot lookup over the backlog store for guard consumers. |
| [`bundle_drift_check.py`](#agentscriptsbundledriftcheckpy) | SessionStart hook: flag when this repo has drifted from the last commit bundled over to a GitHub-blocked work machine. |
| [`ci_status.py`](#agentscriptscistatuspy) | ci_status.py — is CI green on a branch, and if not, since when. |
| [`cli_common.py`](#agentscriptsclicommonpy) | Shared CLI helpers used across agent-toolkit scripts. |
| [`copilot_author_model.py`](#agentscriptscopilotauthormodelpy) | copilot_author_model.py — the model a Copilot CLI session is routed to. |
| [`copilot_work_python.py`](#agentscriptscopilotworkpythonpy) | Run the fixed set of toolkit scripts used by Copilot skills. |
| [`decision_registry.py`](#agentscriptsdecisionregistrypy) | decision_registry.py — promote settled grill decisions into the decision registry. |
| [`dev_status.py`](#agentscriptsdevstatuspy) | dev_status.py — forwarder to work_tracker.py, removed once every machine is switched. |
| [`failure_contract.py`](#agentscriptsfailurecontractpy) | Shared failure-state contract for agent-run scripts. |
| [`fault_checkpoint.py`](#agentscriptsfaultcheckpointpy) | Named crash points for proving what a killed process leaves behind. |
| [`foreman_authority.py`](#agentscriptsforemanauthoritypy) | The operator's written grant for an unattended foreman run. |
| [`foreman_land.py`](#agentscriptsforemanlandpy) | foreman_land.py — the foreman's landing, mutant and staged-size checks. |
| [`foreman_queue.py`](#agentscriptsforemanqueuepy) | Pick an unattended foreman run's next items, and keep its per-run ledger. |
| [`foreman_watch_check.py`](#agentscriptsforemanwatchcheckpy) | Claude Stop / Copilot agentStop hook: warn about a busy, unwatched run. |
| [`gen_adversarial_review.py`](#agentscriptsgenadversarialreviewpy) | gen_adversarial_review.py — regenerate the adversarial-review skill copies (one per harness, named in HARNESS_TABLE) from one canonical template. |
| [`gen_hooks.py`](#agentscriptsgenhookspy) | gen_hooks.py — compile lifecycle hooks across Claude, Copilot, and agy. |
| [`gen_interfaces.py`](#agentscriptsgeninterfacespy) | gen_interfaces.py — regenerate INTERFACES.md mechanically from the sources. |
| [`gen_keybinds.py`](#agentscriptsgenkeybindspy) | Regenerate the opencode leader-chord table in the parity doc from an opencode binary. |
| [`gen_permissions.py`](#agentscriptsgenpermissionspy) | gen_permissions.py — compile the shared bash-permission matrix into every seed. |
| [`gen_shell_completion.py`](#agentscriptsgenshellcompletionpy) | Generate a zsh `#compdef` completion file for a harness CLI. |
| [`gen_skills.py`](#agentscriptsgenskillspy) | gen_skills.py — regenerate the generated skill copies (every skill in `SKILLS`) from one template per skill, plus a shared per-harness capability table. Each skill covers the harnesses listed for it in `SKILL_HARNESSES`: most cover every harness in `harness_spec.ALL_NAMES`; foreman covers only claude/copilot — see AGENTS.md's "Harness maintenance tiers" section. |
| [`gen_skills_params.py`](#agentscriptsgenskillsparamspy) | gen_skills_params.py — per-(skill, harness) content tables for gen_skills.py. |
| [`grill.py`](#agentscriptsgrillpy) | grill.py — grill-me session state CLI. All session mutations go through here. |
| [`guard_rails.py`](#agentscriptsguardrailspy) | Pre-tool guard shared by every harness: refuse a write into a repository's main checkout while a backlog item for that repository is in progress (except a write under a repo-declared, gitignored provenance root -- see ``.guard-rails.json`` and the module's ``_declared_provenance_roots``), warn when the current worktree's base has fallen behind ``origin/main`` (or ``origin/<integration_branch>`` for an item that declares one), (Bash, Claude Code, agy and Copilot) deny the git-native ways to defeat the no-commit-on-main git hook (``githooks/pre-commit`` / ``githooks-global/pre-commit``), and require an active backlog-item claim before a write that points at an in-progress item. It also denies a write into the question-answers data directory and a Bash command naming that data path -- a deterrent against a worker forging the foreman's answer, not a security boundary (any command line naming the path is refused, including other commands' arguments). |
| [`guard_rails_report.py`](#agentscriptsguardrailsreportpy) | guard_rails_report.py — read-only report over the guard-rails audit log. |
| [`guidance_audit.py`](#agentscriptsguidanceauditpy) | guidance_audit.py — audit-by-inspection for hand-authored, agent-facing docs. |
| [`harness_discovery_check.py`](#agentscriptsharnessdiscoverycheckpy) | SessionStart hook + CLI: detect when a harness's instruction-file discovery behavior changes, without pinning harness versions in the repo. |
| [`harness_spec.py`](#agentscriptsharnessspecpy) | Declarative harness specification registry. |
| [`herdr_queue_runner.py`](#agentscriptsherdrqueuerunnerpy) | Launch supported agents in herdr tabs to work backlog items; a worker launch prints a `commit_approval` field with that harness's commit-gate transport. |
| [`link_drift_check.py`](#agentscriptslinkdriftcheckpy) | SessionStart hook + CLI: flag when a managed symlink on this machine no longer points where links.toml says it should. |
| [`link_inspect.py`](#agentscriptslinkinspectpy) | link_inspect.py — link inspection, path classification, drift finding, and the self-contained audit assembly for install.py's ``--check-links`` audit and link_drift_check.py's SessionStart hook. |
| [`llm_backends.py`](#agentscriptsllmbackendspy) | llm_backends.py — shared subprocess plumbing for CLI-agent backends (agy, opencode, pi, copilot). Extracted from adversarial_review.py so work_tracker.py's recap generation can reuse the same process-lifecycle handling (timeouts, process-group kills, opencode JSON-event parsing) with its own timeout and model choices, without duplicating it. |
| [`migration_lock.py`](#agentscriptsmigrationlockpy) | Machine-wide migration lock: writers share it, the toolkit-home migrator owns it. |
| [`notify.py`](#agentscriptsnotifypy) | Cross-platform agent notification dispatcher. |
| [`opencode_trust.py`](#agentscriptsopencodetrustpy) | Control per-session trust for the supported OpenCode permission plugin. |
| [`outlook_calendar.py`](#agentscriptsoutlookcalendarpy) | outlook_calendar.py — CLI tool and agent interface for Windows Outlook Calendar via PowerShell COM. |
| [`outlook_email.py`](#agentscriptsoutlookemailpy) | outlook_email.py — CLI tool and agent interface for Windows Outlook via PowerShell COM. |
| [`permission_matrix.py`](#agentscriptspermissionmatrixpy) | Declarative bash-permission matrix shared by every harness's global seed. |
| [`quota_status.py`](#agentscriptsquotastatuspy) | quota_status.py — report every harness's account quota as one JSON shape. |
| [`rename_transition.py`](#agentscriptsrenametransitionpy) | Temporary machinery for the clean-break renames: env fallbacks and store transforms. |
| [`seed_hook_subset_guard.py`](#agentscriptsseedhooksubsetguardpy) | seed_hook_subset_guard.py — refuse a commit that drops a seed's SessionStart hook groups. |
| [`sessionstart_checks.py`](#agentscriptssessionstartcheckspy) | sessionstart_checks.py — run the SessionStart context checks concurrently. |
| [`settings_seed.py`](#agentscriptssettingsseedpy) | Copy-once settings seeding, adoption, reseed, and drift detection. |
| [`settings_seed_drift_check.py`](#agentscriptssettingsseeddriftcheckpy) | SessionStart hook + CLI: detect (and optionally fix) drift between the live ``~/.claude/settings.json`` / ``~/.config/opencode/opencode.jsonc`` / ``~/.pi/agent/settings.json`` / ``~/.gemini/config/hooks.json`` / (under WSL) the Windows-side VS Code ``settings.json`` and ``keybindings.json`` and their seeds in this repo. |
| [`setup_check.py`](#agentscriptssetupcheckpy) | Check that this machine's agent-toolkit install works, then say what to type first. |
| [`stale_cache_check.py`](#agentscriptsstalecachecheckpy) | Claude Code UserPromptSubmit hook: stop one prompt that would resend a large context whose prompt cache has certainly expired. |
| [`standup.py`](#agentscriptsstanduppy) | standup.py — /standup skill CLI and read-only fetch service. |
| [`standup_adapters.py`](#agentscriptsstandupadapterspy) | standup_adapters.py — provider-agnostic adapter interfaces for /standup. |
| [`statusline.py`](#agentscriptsstatuslinepy) | Claude Code status line: render the model name and a color-coded context window usage bar with the used percentage, from the JSON session payload Claude Code pipes to this script on stdin. |
| [`ticket_artifacts.py`](#agentscriptsticketartifactspy) | ticket_artifacts.py — find and file away untracked files in a ticket worktree. |
| [`to_tickets_runner.py`](#agentscriptstoticketsrunnerpy) | to_tickets_runner.py — create a linked batch of work_tracker.py backlog items from a confirmed vertical-slice/tracer-bullet ticket breakdown. |
| [`toolkit_checkout.py`](#agentscriptstoolkitcheckoutpy) | Locate the agent-toolkit source checkout. |
| [`work_tracker.py`](#agentscriptsworktrackerpy) | work_tracker.py v2 — slug IDs, structured dependency graph, pure render. |
| [`work_tracker_commands.py`](#agentscriptsworktrackercommandspy) | Canonical work_tracker subcommand names, shared by CLI dispatch and slug validation. |
| [`work_tracker_formatting.py`](#agentscriptsworktrackerformattingpy) | Pure text-formatting helpers shared by the backlog dashboard and recap. |
| [`work_tracker_mutation.py`](#agentscriptsworktrackermutationpy) | Typed mutation service and transaction manager for work_tracker (Candidate 12). |
| [`work_tracker_read.py`](#agentscriptsworktrackerreadpy) | Pure read-only facade over the work_tracker backlog store. |
| [`work_tracker_storage.py`](#agentscriptsworktrackerstoragepy) | Backlog persistence, lock coordination, and journal primitives. |
| [`work_tracker_types.py`](#agentscriptsworktrackertypespy) | Backlog data model — the on-disk shapes shared across the work_tracker stack. |
| [`worker_invariant_audit.py`](#agentscriptsworkerinvariantauditpy) | worker_invariant_audit.py — read-only audit of real pi worker runs. |
| [`worker_policy.py`](#agentscriptsworkerpolicypy) | Foreman-worker capability policy: what an unattended worker may not do, and what it may do once per foreman approval. |
| [`worker_run_metrics.py`](#agentscriptsworkerrunmetricspy) | worker_run_metrics.py — read-only worker-run metrics report. |
| [`worktree.py`](#agentscriptsworktreepy) | worktree.py — automated worktree creation and dependency bootstrapping. |
| [`worktree_provenance.py`](#agentscriptsworktreeprovenancepy) | Per-worktree backlog provenance: one explicit marker, shared predicates. |

### `agent-scripts/adversarial_review.py`

adversarial_review.py — one-shot adversarial critique of a plan from a non-Claude backend. Single-round by design: the multi-round loop, plan revision, and convergence judgment all require LLM reasoning and live in prose instructions, not here.

- Installed at: `~/.agent-toolkit/scripts/adversarial_review.py` (all harnesses)
- Entrypoint: executable, `#!/usr/bin/env python3`
- CLI (`argparse`): one-shot adversarial critique of a plan from a non-Claude backend
  - `--quiet/-q`
  - `--verbose/-v`
- Subcommands:
  - `detect [--mode {text-only,grounded}]` — list available backends as JSON
    - `--mode` — contract view to report: text-only (default) or grounded (checks the per-mode read-reach override, so a containment-dependent backend reports as unavailable for grounded mode when containment is unavailable) (choices: text-only, grounded; default: text-only)
  - `probe [--backend NAME[,NAME...]]` — probe each backend's model pool and report per-model availability and the installed CLI version as JSON
    - `--backend` — probe only these backend(s) (comma-separated list allowed) instead of every installed backend in priority order; an entry not installed is reported as not_installed, not an error
  - `review [<plan-file-or-text>] [--diff] [--image PATH] [--backend NAME[,NAME...]] [--dir <DIR>] [--text-only] [--spec FILE] [--focus-file <FOCUS_FILE>] [--model-index N] [--exclude-backend NAME] [--author-model ID] [--diff-path PATHSPEC] [--prompt-only] [--run-id ID] [--allow-extra-round]` — get one critique from the priority-selected (per-run rotated) backend
    - `plan` (nargs: ?)
    - `--diff` — review the staged diff (git diff --cached in --dir) for bugs instead of critiquing a plan; do not also pass a plan (default: False)
    - `--image` — attach an image file to the review (repeatable), sending the images plus the rubric to a vision-capable backend; the review then runs text-only, and is mutually exclusive with --diff. Images are size/count/format limited, and a backend without a headless image flag (agy) is skipped or fails explicitly, never a silent text-only fallback
    - `--backend` — force backend(s) in order, first success wins (comma-separated list allowed) instead of priority-order fallback; a single name keeps the strict one-backend-only contract, while a list skips an entry that is not installed with a notice. Turns backend rotation off: every round uses the named backend(s)
    - `--dir` — root directory of the codebase to inspect in grounded review (defaults to current working directory)
    - `--text-only` — disable codebase exploration and run ungrounded text-only critique (default: False)
    - `--spec` — with --diff, the spec the change implements: the reviewer adds a separate Spec: section of missing, unrequested, or wrongly implemented requirements, each quoting the spec line, plus any parse of display text or compiled internals its Source line does not justify
    - `--focus-file` — path to a file of plan-specific risk hints, appended to the critique prompt as areas to scrutinize (supplements, not replaces, the generic adversarial mandate)
    - `--model-index` — 0-based index into the selected backend's model pool (ADVERSARIAL_REVIEW_{CODEX,AGY,PI,OPENCODE,COPILOT}_MODEL_POOL) for this call, for manually pinning one pool entry. Turns backend rotation off (a pool-skip can still advance within the backend). An explicit index selects the pool even when a single-model override is set, and is a hard error if the pool is unset/empty or the index is out of range. Usually paired with --backend.
    - `--exclude-backend` — skip this backend in priority-order selection (repeatable) — blunter than --author-model: it drops a whole harness, so on a single-backend machine it drops everything; cannot be combined with --backend
    - `--author-model` — the model id of the session asking for the review: every candidate whose model resolves to that id's family is dropped from priority-order selection, so the reviewer is not the author's own model family (set ADVERSARIAL_REVIEW_FAMILY_ALIASES where the family guess needs correcting: a provider-prefixed id such as anthropic.claude-sonnet resolves to its provider, so it needs anthropic=claude). Omitted: nothing is excluded and the header says so. A routing mode, not a model id, is refused before any family is resolved: 'auto' (and its provider-prefixed or suffixed spellings) would exclude nobody while the header said otherwise — a Copilot `--model auto` session gets its real id from ~/.agent-toolkit/scripts/copilot_author_model.py. Exclusion is priority-order only: with --model-index (or a single-model override) the named model runs unchanged and the header still prints the author family
    - `--diff-path` — with --diff, limit the staged diff to this git pathspec (repeatable; ':!<glob>' excludes) — for splitting a diff too large for one review
    - `--prompt-only` — print the prompt this review would send and exit, calling no backend and spending no round (for a caller's own reviewer) (default: False)
    - `--run-id` — stable id for one iterative critique session; the per-round cap is enforced by counting reviews per run-id (or per plan file when omitted), and the same key's history rotates priority-order selection so each round prefers the model family that served least recently (then the backend, then the pool entry) and demotes one that failed earlier in the run. The adversarial-review skill passes one for the whole loop.
    - `--allow-extra-round` — permit review calls beyond the per-run cap (for a user who deliberately wants another round); an extra round still records which slot served and which failed, so rotation continues (default: False)
  - `panel [<plan-file-or-text>] [--backends NAME[,NAME...]] [--author-model ID] [--transcript PATH] [--dir <DIR>] [--text-only] [--focus-file <FOCUS_FILE>] [--run-id ID] [--allow-extra-round]` — run a multi-model panel discussion (round 1 parallel, one cross-round, synthesis)
    - `plan` (nargs: ?)
    - `--backends` — the panelists as backends (comma-separated, at least 2 distinct), each a known backend name (run the `detect` action to see which are installed). Omitted: one panelist per distinct model family over every eligible backend's model pool, which is what a single-backend machine with a multi-family pool needs to run a panel at all
    - `--author-model` — the model id of the session asking for the panel: every panelist whose model resolves to that id's family is dropped from the roster, so no reviewer is the author's own model family (set ADVERSARIAL_REVIEW_FAMILY_ALIASES where the family guess needs correcting). Omitted: nothing is excluded. A routing mode, not a model id, is refused before any family is resolved or any panelist is probed: 'auto' (and its provider-prefixed or suffixed spellings) would exclude nobody while looking like it did — a Copilot `--model auto` session gets its real id from ~/.agent-toolkit/scripts/copilot_author_model.py. Applied to an explicit --backends roster too, which otherwise keeps its meaning (one panelist per named backend)
    - `--transcript` — transcript file (append-only, never truncated); default a unique timestamped file under the data dir. Printed at start.
    - `--dir` — root directory of the codebase to inspect in the grounded round 1 (defaults to current working directory)
    - `--text-only` — disable codebase exploration for round 1 (round 2 is always text-only) (default: False)
    - `--focus-file` — path to a file of plan-specific risk hints, appended to the round-1 brief
    - `--run-id` — stable id for the per-run round cap (one panel consumes one round, keyed by --run-id or the plan-file path)
    - `--allow-extra-round` — permit panel runs beyond the per-run cap (default: False)
  - `panel-worker --backend NAME --prompt-file PATH [--model-index N] [--dir <DIR>] [--text-only]`
    - `--backend` (required)
    - `--prompt-file` (required)
    - `--model-index` — pool index this panelist pins, as the parent's slot named it (omitted: the runner's own configured-model resolution)
    - `--text-only` (default: False)
  - `bind-notes <artifact>` — stamp <artifact>'s critique-notes companion with the artifact's content hash
  - `check-notes <artifact>` — print whether <artifact>'s critique-notes binding is current, stale, unbound, missing, or no-artifact (returned statuses exit 0; read errors are unclassified exit 1)
- Environment: `ADVERSARIAL_REVIEW_AGY_MODEL`, `ADVERSARIAL_REVIEW_AGY_MODEL_POOL`, `ADVERSARIAL_REVIEW_AGY_TIMEOUT_SECONDS`, `ADVERSARIAL_REVIEW_CODEX_EFFORT`, `ADVERSARIAL_REVIEW_CODEX_MODEL`, `ADVERSARIAL_REVIEW_CODEX_MODEL_POOL`, `ADVERSARIAL_REVIEW_CODEX_TIMEOUT_SECONDS`, `ADVERSARIAL_REVIEW_COPILOT_MODEL`, `ADVERSARIAL_REVIEW_COPILOT_MODEL_POOL`, `ADVERSARIAL_REVIEW_COPILOT_TIMEOUT_SECONDS`, `ADVERSARIAL_REVIEW_FAMILY_ALIASES`, `ADVERSARIAL_REVIEW_OPENCODE_MODEL`, `ADVERSARIAL_REVIEW_OPENCODE_MODEL_POOL`, `ADVERSARIAL_REVIEW_OPENCODE_TIMEOUT_SECONDS`, `ADVERSARIAL_REVIEW_PI_MODEL`, `ADVERSARIAL_REVIEW_PI_MODEL_POOL`, `ADVERSARIAL_REVIEW_PI_TIMEOUT_SECONDS`, `ADVERSARIAL_REVIEW_TIMEOUT_SECONDS`
- Filesystem constants:
  - `_PANEL_SCRIPT = str(Path(__file__).resolve())`
- Explicit exit codes: `1`, `2`
- Failure states: `author-family`, `config-error`, `eligible-exhausted` (fallback), `empty-diff`, `excluded`, `git-failed`, `image-capability`, `interrupted`, `invalid-request`, `isolation`, `no-backend` (fallback), `no-sandbox` (fallback), `notes-missing`, `output-locked`, `panel-failed`, `panel-no-backend`, `payload-size`, `quarantined`, `quota-cooldown`, `round-cap`, `run-state`, `timeout`, `timeout-ceiling`, `tool-denied`, `unclassified`, `usage`
- Depends on: `agent_toolkit_paths.py`, `cli_common.py`, `failure_contract.py`, `llm_backends.py`, `migration_lock.py`, `rename_transition.py`
- Exceptions:
  - `class ReviewError(Exception)` — Facade-level failure: configuration or request shape, not a backend.
  - `class NoBackendAvailableError(ReviewError)` — No reviewer of a non-author family is available.
  - `class UnknownBackendError(ReviewError)` — The forced ``--backend`` is not present on PATH.
  - `class ModelIndexConfigError(ReviewError)` — ``--model-index`` names a pool that is unset/empty or an out-of-range index.
  - `class ImageInputError(ReviewError)` — An image request failed validation (bad path, count, size, or format).
  - `class ImageSupportError(ReviewError)` — A forced backend cannot accept image input (no headless image flag).
  - `class AllBackendsFailedError(BackendError)` — Every candidate backend was tried and failed (or was size-ruled-out).
  - `class PanelError(ReviewError)` — Panel-level failure: fewer than 2 usable backends, or no synthesis.
- Public classes:
  - `class ReviewRequest` — One review request for :func:`review_plan`.
  - `class ReviewResult` — A successful critique: the backend used, its response, and diagnostics.
  - `class ReviewOutcome(StrEnum)` — Failure states behind this script's footer lines across its subcommands.
- Public functions:
  - `build_prompt(plan_text: str, focus_hints: str | None, *, grounded: bool = True, diff: bool = False, images: tuple[str, ...] = (), spec_text: str | None = None) -> str` — Build the critique prompt, optionally inserting plan-specific focus hints.
  - `die(msg: str, *, outcome: ReviewOutcome = ReviewOutcome.UNCLASSIFIED) -> NoReturn` — Print an error to stderr, prefixed for this script, and exit with status 1.
  - `sanitize_plan_text(plan_text: str) -> tuple[str, int]` — Strip ephemeral review debris headers/sections from a plan.
  - `read_staged_diff(target_dir: Path, pathspecs: list[str] | None = None) -> str` — Return the staged diff (``git diff --cached``) of the repo at ``target_dir``.
  - `resolve_plan_text(arg: str) -> str` — Resolve a CLI argument to plan text: a file's contents, or the arg itself.
  - `round_count_for(state: dict[str, object]) -> int` — The number of reviews already recorded for a run's state dict.
  - `would_exceed_cap(count: int) -> bool` — True when ``count`` already reaches the cap (the call must be refused).
  - `record_review(state: dict[str, object]) -> dict[str, object]` — Return a copy of ``state`` with the review count incremented and the ``updated`` timestamp refreshed.
  - `rotation_history_for(key: str) -> tuple[str, ...]` — The backends that served ``key``'s earlier rounds, oldest first.
  - `run_codex(prompt: str, *, model_index: int | None = None, mode: str | None = None, target_dir: Path | None = None, images: list[str] | None = None) -> str` — Run the ``codex`` backend and return its critique text.
  - `run_agy(prompt: str, *, model_index: int | None = None, mode: str | None = None, target_dir: Path | None = None) -> str` — Run the ``agy`` backend and return its critique text.
  - `run_opencode(prompt: str, *, model_index: int | None = None, mode: str | None = None, target_dir: Path | None = None, images: list[str] | None = None) -> str` — Run the ``opencode`` backend's adversary agent and return its critique text.
  - `run_copilot(prompt: str, *, model_index: int | None = None, mode: str | None = None, target_dir: Path | None = None, images: list[str] | None = None) -> str` — Run the ``copilot`` backend and return its critique text.
  - `run_pi(prompt: str, *, model_index: int | None = None, mode: str | None = None, target_dir: Path | None = None, images: list[str] | None = None) -> str` — Run the ``pi`` backend and return its critique text.
  - `backend_label(backend: str, *, model_index: int | None = None, model: object = _UNSET) -> str` — Return ``backend``'s display label, appending the resolved model if any.
  - `rotation_order(candidates: list[str], history: Sequence[str], failed: Sequence[str] = ()) -> list[str]` — Order ``candidates`` so the next round tries the healthiest backend first.
  - `slot_rotation_order(slots: Sequence[tuple[str, str | None]], served: Sequence[tuple[str, str | None]] = (), failed: Sequence[tuple[str, str | None]] = (), failed_backends: Sequence[str] = (), aliases: Mapping[str, str] | None = None) -> list[tuple[str, str | None]]` — Order ``(backend, model)`` slots for the next round of one run.
  - `review_plan(request: ReviewRequest, *, verbose: bool = False, quiet: bool = False) -> ReviewResult` — Run one adversarial review of ``request.plan_text`` and return the result.
  - `run_panel(plan_text: str, backends: Sequence[str] | None, *, focus_hints: str | None, transcript_path: Path, target_dir: Path, text_only: bool, author_model: str | None = None) -> tuple[str, list[str]]` — Run the panel and return ``(summary_text, failure_lines)``.
  - `build_parser() -> argparse.ArgumentParser` — Build the full argument parser for every subcommand.
  - `critique_notes_path(artifact: Path) -> Path` — Return the ``<artifact without suffix>-critique-notes.md`` companion.
  - `artifact_digest(artifact: Path) -> str` — Return the SHA-256 hex digest of the artifact's raw bytes.
  - `bind_notes(artifact: Path) -> Path` — Stamp the artifact's digest as the notes file's first line.
  - `notes_status(artifact: Path) -> str` — Classify the artifact's critique-notes binding (see check-notes).
  - `ensure_data_dir() -> None` — Create the shared artifact directory if it is missing.
- Subcommand handlers: `cmd_detect`, `cmd_probe`, `cmd_review`, `cmd_panel`, `cmd_panel_worker`, `cmd_bind_notes`, `cmd_check_notes`
- Tested by: `test/test_adversarial_review.py`, `test/test_adversarial_review_concurrency.py`, `test/test_adversarial_review_panel.py`, `test/test_gen_skills.py`, `test/test_migration_lock_adoption.py`, `test/test_timing.py`

### `agent-scripts/agent_toolkit_paths.py`

Single source of truth for toolkit data paths.

- Installed at: `~/.agent-toolkit/scripts/agent_toolkit_paths.py` (all harnesses)
- Entrypoint: not executable, `#!/usr/bin/env python3`
- CLI: none (library module).
- Filesystem constants:
  - `TOOLKIT_HOME_POINTER_RELPATH = Path('data') / 'toolkit_state.json'`
- Exceptions:
  - `class LayoutError(Exception)` — Raised when the layout pointer is malformed or the override is invalid.
  - `class UnknownDomainError(ValueError)` — Raised when :func:`path_for` is asked for an unregistered domain.
- Public classes:
  - `class Resolver` — Resolve toolkit data paths with per-process caching.
- Public functions:
  - `path_for(domain: str) -> Path` — Resolve ``domain`` using :data:`DEFAULT_RESOLVER`.
  - `toolkit_root(home: Path | None = None) -> Path` — Return ``$AGENT_TOOLKIT_HOME``, or ``<home>/.agent-toolkit``.
- Tested by: `test/test_adversarial_review.py`, `test/test_agent_toolkit_paths.py`, `test/test_gen_interfaces.py`, `test/test_grill.py`, `test/test_grill_footer.py`, `test/test_guard_rails.py`, `test/test_guard_rails_copilot_apply_patch.py`, `test/test_guard_rails_copilot_bash.py`, `test/test_guard_rails_provenance.py`, `test/test_guard_rails_question_answers.py`, `test/test_guard_rails_report.py`, `test/test_guard_rails_stale_base.py`, `test/test_guard_rails_topology.py`, `test/test_herdr_queue_runner.py`, `test/test_install.py`, `test/test_llm_backends.py`, `test/test_machine_id.py`, `test/test_migration_lock_adoption.py`, `test/test_rename_transition.py`, `test/test_slug_check.py`, `test/test_ticket_artifacts.py`, `test/test_to_tickets_runner.py`, `test/test_to_tickets_runner_footer.py`, `test/test_work_tracker.py`, `test/test_work_tracker_acceptance.py`, `test/test_work_tracker_footer.py`, `test/test_work_tracker_footer_subprocess.py`, `test/test_work_tracker_mutation.py`, `test/test_work_tracker_validate.py`, `test/test_worker_policy.py`, `test/test_worktree_footer.py`

### `agent-scripts/agy_workspace_trust.py`

Read-modify-write agy's ``trustedWorkspaces`` list safely.

- Installed at: `~/.agent-toolkit/scripts/agy_workspace_trust.py` (all harnesses)
- Entrypoint: not executable, `#!/usr/bin/env python3`
- CLI (`argparse`): Read-modify-write agy's ``trustedWorkspaces`` list safely.
  - `--settings` — path to settings.json (default: ~/.gemini/antigravity-cli/settings.json)
- Subcommands:
  - `add <dir>` — trust a directory
    - `dir` — directory path to trust
  - `remove <dir>` — untrust a directory
    - `dir` — directory path to untrust
  - `prune` — remove entries whose path no longer exists
  - `list` — print trusted workspace entries
- Filesystem constants:
  - `SETTINGS_DEFAULT = Path.home() / '.gemini' / 'antigravity-cli' / 'settings.json'`
- Depends on: `cli_common.py`
- Exceptions:
  - `class TrustSettingsError(RuntimeError)` — A settings edit that must not proceed, with a reason fit to show the user.
- Public functions:
  - `settings_path() -> Path` — The default agy settings.json path (expanduser'd).
  - `load_settings(path: object) -> dict[str, object]` — Parse ``path``; raises :class:`TrustSettingsError` on a missing file, invalid JSON, or a non-object root (the ``trustedWorkspaces`` shape is validated by :func:`trusted_entries`, not here).
  - `trusted_entries(path: object) -> list[str]` — The ``trustedWorkspaces`` entries of ``path`` (missing key -> ``[]``).
  - `ensure_trusted(dir_path: object, *, path: object = None) -> bool` — Add ``dir_path`` (resolved) to ``trustedWorkspaces`` if its exact spelling is not already present; True if changed.
  - `remove_trusted(dir_path: object, *, path: object = None) -> bool` — Remove ``dir_path`` (resolved) from ``trustedWorkspaces`` if present; True if changed.
  - `prune_trusted(*, path: object = None) -> list[str]` — Remove every entry whose path no longer exists; returns the removed entries.
- Tested by: `test/test_agy_workspace_trust.py`

### `agent-scripts/analyze_sessions.py`

analyze_sessions.py — multi-harness session analysis tool.

- Installed at: `~/.agent-toolkit/scripts/analyze_sessions.py` (all harnesses)
- Entrypoint: executable, `#!/usr/bin/env python3`
- CLI (`argparse`): Multi-harness session analysis tool across pi, Claude Code, opencode, Copilot CLI, agy, and Codex.
  - `--quiet/-q`
  - `--verbose/-v`
- Subcommands:
  - `cost [--harness {all,pi,claude,opencode,copilot,agy,codex}] [--since <SINCE>] [--until <UNTIL>] [--cwd <CWD>] [--model <MODEL>] [--session <SESSION>] [--limit <LIMIT>] [--grep <GREP>] [--json] [--quiet] [--verbose] [--by {total,day,project,harness,model,session,item}] [--no-subagents]` — token and USD cost analysis and rollups
    - `--harness` — harness to analyze: all, pi, claude, opencode, copilot, agy, codex (default: all; note: agy is opt-in and excluded from 'all') (choices: all, pi, claude, opencode, copilot, agy, codex; default: all)
    - `--since` — filter sessions on/after date/time (ISO 8601 YYYY-MM-DD or YYYY-MM-DDTHH:MM:SS, or relative e.g. 7d, today)
    - `--until` — filter sessions on/before date/time (ISO 8601 YYYY-MM-DD or YYYY-MM-DDTHH:MM:SS)
    - `--cwd` — filter by working directory substring
    - `--model` — filter by model name substring
    - `--session` — filter by session ID substring
    - `--limit` — limit number of results
    - `--grep/-g` — filter message text by substring or regex
    - `--json` — emit output as JSON
    - `--by` — rollup grouping: total, day, project, harness, model, session, item (default: total; item = backlog slug from each session's launch prompt, unattributed otherwise) (choices: total, day, project, harness, model, session, item; default: total)
    - `--no-subagents` — exclude subagent / child sessions (included by default)
  - `milestones [--harness {all,pi,claude,opencode,copilot,agy,codex}] [--since <SINCE>] [--until <UNTIL>] [--cwd <CWD>] [--model <MODEL>] [--session <SESSION>] [--limit <LIMIT>] [--grep <GREP>] [--json] [--quiet] [--verbose] [--repo <REPO>]` — per-session time and spend from session start to the first file write
    - `--harness` — harness to analyze: all, pi, claude, opencode, copilot, agy, codex (default: all; note: agy is opt-in and excluded from 'all') (choices: all, pi, claude, opencode, copilot, agy, codex; default: all)
    - `--since` — filter sessions on/after date/time (ISO 8601 YYYY-MM-DD or YYYY-MM-DDTHH:MM:SS, or relative e.g. 7d, today)
    - `--until` — filter sessions on/before date/time (ISO 8601 YYYY-MM-DD or YYYY-MM-DDTHH:MM:SS)
    - `--cwd` — filter by working directory substring
    - `--model` — filter by model name substring
    - `--session` — filter by session ID substring
    - `--limit` — limit number of results
    - `--grep/-g` — filter message text by substring or regex
    - `--json` — emit output as JSON
    - `--repo` — repo root whose file writes count (default: each session's own cwd; sessions with neither root report no-root, never a number)
  - `copilot-credits [--since <SINCE>] [--until <UNTIL>] [--json] [--quiet] [--verbose]` — where Copilot AI credits went, as totals with no session content
    - `--since` — sessions started on/after (YYYY-MM-DD, 30d, today)
    - `--until` — sessions started on/before (YYYY-MM-DD, today)
    - `--json` — emit output as JSON
  - `prompts [--harness {all,pi,claude,opencode,copilot,agy,codex}] [--since <SINCE>] [--until <UNTIL>] [--cwd <CWD>] [--model <MODEL>] [--session <SESSION>] [--limit <LIMIT>] [--grep <GREP>] [--json] [--quiet] [--verbose] [--format {markdown,jsonl}] [--include-subagents]` — list user prompts
    - `--harness` — harness to analyze: all, pi, claude, opencode, copilot, agy, codex (default: all; note: agy is opt-in and excluded from 'all') (choices: all, pi, claude, opencode, copilot, agy, codex; default: all)
    - `--since` — filter sessions on/after date/time (ISO 8601 YYYY-MM-DD or YYYY-MM-DDTHH:MM:SS, or relative e.g. 7d, today)
    - `--until` — filter sessions on/before date/time (ISO 8601 YYYY-MM-DD or YYYY-MM-DDTHH:MM:SS)
    - `--cwd` — filter by working directory substring
    - `--model` — filter by model name substring
    - `--session` — filter by session ID substring
    - `--limit` — limit number of results
    - `--grep/-g` — filter message text by substring or regex
    - `--json` — emit output as JSON
    - `--format` — output format (default: markdown) (choices: markdown, jsonl; default: markdown)
    - `--include-subagents` — include subagent / child sessions (excluded by default)
  - `search [<query>] [--harness {all,pi,claude,opencode,copilot,agy,codex}] [--since <SINCE>] [--until <UNTIL>] [--cwd <CWD>] [--model <MODEL>] [--session <SESSION>] [--limit <LIMIT>] [--grep <GREP>] [--json] [--quiet] [--verbose] [--regex] [--context <CONTEXT>] [--include-subagents]` — search message transcripts
    - `query` — search query text (nargs: ?)
    - `--harness` — harness to analyze: all, pi, claude, opencode, copilot, agy, codex (default: all; note: agy is opt-in and excluded from 'all') (choices: all, pi, claude, opencode, copilot, agy, codex; default: all)
    - `--since` — filter sessions on/after date/time (ISO 8601 YYYY-MM-DD or YYYY-MM-DDTHH:MM:SS, or relative e.g. 7d, today)
    - `--until` — filter sessions on/before date/time (ISO 8601 YYYY-MM-DD or YYYY-MM-DDTHH:MM:SS)
    - `--cwd` — filter by working directory substring
    - `--model` — filter by model name substring
    - `--session` — filter by session ID substring
    - `--limit` — limit number of results
    - `--grep/-g` — filter message text by substring or regex
    - `--json` — emit output as JSON
    - `--regex/-r` — treat query as regular expression
    - `--context/-C` — context lines around match (default: 0) (default: 0)
    - `--include-subagents` — include subagent / child sessions (excluded by default)
- Filesystem constants:
  - `_DEFAULT_ROOT_GETTERS = {'pi': lambda: Path.home() / '.pi' / 'agent' / 'sessions', 'claude': lambda: Path.home() / '.claude' / 'projects', 'opencode': lambda: Path.home() / '.local' / 'share' / 'opencode' / 'opencode.db', 'copilot': lambda: Path.home() / '.copilot' / 'session-store.db', 'agy': lambda: Path.home() / '.gemini' / 'antigravity-cli' / 'brain', 'codex': lambda: Path.home() / '.codex' / 'sessions'}`
- Explicit exit codes: `1`, `2`
- Failure states: `interrupted`, `invalid-regex`, `missing-query`, `no-copilot-logs`, `unclassified`, `usage`
- Depends on: `cli_common.py`, `failure_contract.py`
- Public classes:
  - `class CliState(StrEnum)` — Why an analyze_sessions invocation failed: the states behind its footer.
  - `class SessionRecord`
  - `class SessionQuery` — Typed, immutable filter bundle for query_sessions().
  - `class SkippedRecord` — A tolerated load failure, surfaced as a diagnostic instead of a raise.
  - `class CostSummary` — Aggregated cost/token rollup over a record list (pure builder output).
  - `class SessionQueryResult`
  - `class PiCost` — A pi cost measurement: pi's own price-table estimate, not provider billing.
  - `class AgyCalls` — An AgY call-count measurement: distinct request IDs from gen_metadata.
  - `class SessionMilestone` — Time and spend from session start to the first in-repo file write.
  - `class CopilotCredits` — Credit totals over Copilot sessions; holds nothing from their content.
- Public functions:
  - `normalize_timestamp(ts: object) -> tuple[str, datetime | None]` — Convert string ISO timestamp or int/float epoch ms/s into ISO 8601 string and datetime.
  - `parse_date_boundary(val: str | None, *, is_until: bool = False) -> datetime | None`
  - `calculate_claude_cost(model: str | None, in_tok: int, out_tok: int, cr_tok: int, cw_tok: int, cw_1h_tok: int = 0) -> tuple[float | None, str]` — USD cost of one call; ``cw_1h_tok`` is the part of ``cw_tok`` written with the 1-hour TTL, the rest is priced at the 5-minute rate.
  - `calculate_openai_cost(model: str | None, in_tok: int, out_tok: int, cr_tok: int, cw_tok: int) -> tuple[float | None, str]`
  - `aggregate_cost(records: Sequence[SessionRecord]) -> CostSummary` — Pure builder: aggregate + cost-origin classification over a record list.
  - `query_sessions(query: SessionQuery, *, roots: Mapping[str, Path | None] | None = None) -> SessionQueryResult` — Read-only query/report service over harness session stores.
  - `load_pi_records(base_dir: Path | None = None, since_dt: datetime | None = None, until_dt: datetime | None = None) -> tuple[list[SessionRecord], list[SkippedRecord]]`
  - `pi_session_cost(path: Path) -> PiCost` — Total pi-estimated cost of one session file; never raises.
  - `pi_cost_since(since: datetime, base_dir: Path | None = None) -> PiCost` — Total pi-estimated cost of every pi session since ``since``; never raises.
  - `extract_agy_request_id(data: bytes) -> tuple[str | None, str | None]` — Extract candidate request ID from gen_metadata protobuf data at path 1/4/11.
  - `read_agy_session_calls(db_path: Path) -> AgyCalls` — Count distinct request IDs in one AgY conversation SQLite database.
  - `agy_session_calls(path: Path) -> AgyCalls` — Total distinct request IDs of one AgY conversation SQLite database; never raises.
  - `load_claude_records(base_dir: Path | None = None, since_dt: datetime | None = None, until_dt: datetime | None = None) -> tuple[list[SessionRecord], list[SkippedRecord]]`
  - `load_opencode_records(db_path: Path | None = None, since_dt: datetime | None = None, until_dt: datetime | None = None, cwd_filter: str | None = None, session_filter: str | None = None) -> tuple[list[SessionRecord], list[SkippedRecord]]`
  - `load_copilot_records(db_path: Path | None = None, since_dt: datetime | None = None, until_dt: datetime | None = None, cwd_filter: str | None = None, session_filter: str | None = None) -> tuple[list[SessionRecord], list[SkippedRecord]]`
  - `load_agy_records(base_dir: Path | None = None, since_dt: datetime | None = None, until_dt: datetime | None = None, session_filter: str | None = None) -> tuple[list[SessionRecord], list[SkippedRecord]]`
  - `load_codex_records(base_dir: Path | None = None, since_dt: datetime | None = None, until_dt: datetime | None = None, session_filter: str | None = None, cwd_filter: str | None = None) -> tuple[list[SessionRecord], list[SkippedRecord]]`
  - `load_all_records(harness: str = 'all', since_dt: datetime | None = None, until_dt: datetime | None = None, cwd_filter: str | None = None, model_filter: str | None = None, session_filter: str | None = None, *, include_subagents: bool = True, pi_dir: Path | None = None, claude_dir: Path | None = None, opencode_db: Path | None = None, copilot_db: Path | None = None, agy_dir: Path | None = None, codex_dir: Path | None = None) -> list[SessionRecord]` — Legacy shim: same positional contract and bare-list return as always.
  - `launch_slug_from_prompt(text: str) -> str | None` — The backlog slug named by a session's launch prompt, else None.
  - `load_launch_slugs(roots: Mapping[str, Path | None] | None = None) -> dict[tuple[str, str], str]` — Map ``(harness, session_id)`` to the slug named by its launch prompt.
  - `pi_session_first_write(path: Path) -> str | None` — Path of the first file write observed in one pi session, or None.
  - `session_milestones(harness: str, base_dir: Path | None = None, *, repo: str | None = None, since: datetime | None = None, until: datetime | None = None, model: str | None = None, session: str | None = None, cwd: str | None = None) -> tuple[list[SessionMilestone], list[SkippedRecord]]` — Per-session first-file-write milestones for one measurable harness.
  - `copilot_credits(root: Path, since: datetime | None = None, until: datetime | None = None) -> CopilotCredits` — Total the AI credits of the Copilot sessions started in a date range.
  - `build_parser() -> argparse.ArgumentParser`
- Subcommand handlers: `cmd_cost`, `cmd_milestones`, `cmd_copilot_credits`, `cmd_prompts`, `cmd_search`
- Tested by: `test/test_analyze_sessions.py`, `test/test_failure_contract.py`, `test/test_worker_run_metrics.py`

### `agent-scripts/backlog_claim_lookup.py`

Read-only snapshot lookup over the backlog store for guard consumers.

- Installed at: `~/.agent-toolkit/scripts/backlog_claim_lookup.py` (all harnesses)
- Entrypoint: not executable, `#!/usr/bin/env python3`
- CLI: none (library module).
- Environment: `GUARD_RAILS_STORE`
- Depends on: `agent_toolkit_paths.py`, `work_tracker_storage.py`
- Public classes:
  - `class ClaimInfo` — The fields of a claim record the guard's verdict logic reads.
  - `class BacklogClaimLookup(Protocol)` — Read-only view of the backlog store, as guard consumers need it.
  - `class LocalClaimLookup` — Read-only snapshot view over the backlog store: the one item-reading implementation (moved here from guard_rails.py) until candidate 6 lands as the shared read facade.
- Public functions:
  - `layout_error() -> agent_toolkit_paths.LayoutError | None` — The layout error that stops the backlog store resolving now, if any.
  - `backlog_items_path() -> Path` — Where the backlog store lives.
- Tested by: `test/test_backlog_claim_lookup.py`, `test/test_guard_rails.py`, `test/test_guard_rails_claim.py`, `test/test_guard_rails_stale_base.py`, `test/test_work_tracker_read.py`

### `agent-scripts/bundle_drift_check.py`

SessionStart hook: flag when this repo has drifted from the last commit bundled over to a GitHub-blocked work machine.

- Installed at: `~/.agent-toolkit/scripts/bundle_drift_check.py` (all harnesses)
- Entrypoint: not executable, `#!/usr/bin/env python3`
- CLI (`argparse`): Flag when this repo has drifted from the last commit bundled over to a GitHub-blocked work machine.
  - `--quiet/-q`
  - `--verbose/-v`
- Subcommands:
  - `check` — print a drift note if HEAD is ahead of the marker (default)
  - `mark [<sha>]` — record the given (or current HEAD) commit as last-bundled
    - `sha` — commit to record (defaults to HEAD) (nargs: ?)
- Filesystem constants:
  - `REPO = Path(__file__).resolve().parents[1]`
  - `STATE_DIR = Path.home() / '.local' / 'state' / 'agent-toolkit'`
  - `MARKER = STATE_DIR / 'last-bundled-commit'`
- Explicit exit codes: `1`
- Depends on: `cli_common.py`
- Public functions:
  - `build_parser() -> argparse.ArgumentParser`
- Subcommand handlers: `cmd_check`, `cmd_mark`
- Tested by: `test/test_bundle_drift_check.py`

### `agent-scripts/ci_status.py`

ci_status.py — is CI green on a branch, and if not, since when.

- Installed at: `~/.agent-toolkit/scripts/ci_status.py` (all harnesses)
- Entrypoint: executable, `#!/usr/bin/env python3`
- CLI (`argparse`): no `description=` set
  - `--repo` — a checkout of the repository (required)
  - `--branch` — the branch to report on
  - `--commit` — the commit to wait for
  - `--timeout-s` — wait limit (default: 1200)
  - `--poll-s` — poll interval (default: 15)
- Explicit exit codes: `1`, `2`, `3`, `4`
- Failure states: `interrupted`, `unclassified`, `unknown`, `usage`
- Depends on: `cli_common.py`, `failure_contract.py`
- Exceptions:
  - `class UnknownStatusError(RuntimeError)` — GitHub could not be asked, or its answer was not understood.
- Public classes:
  - `class CiState(StrEnum)` — Why ci_status printed no answer.
- Public functions:
  - `fetch_runs(repo: str, branch: str) -> list[dict[str, str]]` — The branch's last ``WINDOW`` push runs, newest first.
  - `wait_for_commit(repo: str, commit: str, timeout_s: float, poll_s: float) -> tuple[int, list[str]]` — ``describe`` for one commit's push runs, once every one has finished.
  - `describe(runs: list[dict[str, str]]) -> tuple[int, list[str]]` — The exit code and one line per workflow for ``runs``, newest first.
- Tested by: `test/test_ci_status.py`, `test/test_failure_contract.py`

### `agent-scripts/cli_common.py`

Shared CLI helpers used across agent-toolkit scripts.

- Installed at: `~/.agent-toolkit/scripts/cli_common.py` (all harnesses)
- Entrypoint: not executable, no shebang
- CLI: none (library module).
- Environment: `AGENT_TOOLKIT_TIMING`, `NO_COLOR`, `TERM`, `XDG_STATE_HOME`
- Depends on: `migration_lock.py`
- Exceptions:
  - `class ModelCatalogueError(ValueError)` — A model catalogue could not be read or did not have an expected shape.
  - `class JsonlWriteError(Exception)` — Raised by append_jsonl(..., on_error="raise") when the write fails.
  - `class VersionLookupError(RuntimeError)` — A backend binary's ``--version`` could not be read.
- Public classes:
  - `class ModelCatalogue` — A fail-loud model catalogue with optional per-model thinking levels.
  - `class Palette` — ANSI colorizer that no-ops when color isn't appropriate.
- Public functions:
  - `guard_marker_data(directory: str | None) -> tuple[dict[str, object] | None, str | None]` — (parsed marker, problem); only a missing marker is absent.
  - `parse_agy_model_catalogue(output: str) -> ModelCatalogue` — Parse agy's ``id<TAB>Display Name`` model listing.
  - `load_agy_model_catalogue(*, run_command: Callable[..., subprocess.CompletedProcess[str]] | None = None, timeout: int = 60) -> ModelCatalogue` — Read agy's model catalogue, raising instead of silently passing.
  - `load_pi_model_catalogue(*, home: Path | None = None, provider: str | None = None) -> ModelCatalogue` — Read pi's structured models-store.json for one or all providers.
  - `load_copilot_model_catalogue(*, run_acp: Callable[[float], object] | None = None, timeout: int = 60) -> ModelCatalogue` — Read Copilot's session model list over its ACP server, failing loudly.
  - `parse_copilot_acp_models(result: object) -> ModelCatalogue` — Extract Copilot's model list from a validated ``session/new`` result.
  - `copilot_acp_requests(workdir: str) -> list[dict[str, object]]` — The two ACP requests the model list needs, in order.
  - `validate_pinned_model(kind: str, model: str, *, provider: str | None = None, home: Path | None = None, run_command: Callable[..., subprocess.CompletedProcess[str]] | None = None, run_acp: Callable[[float], object] | None = None) -> None` — Fail if a pinned launch model is absent or invalid for kind.
  - `match_model(model: str, catalogue: ModelCatalogue, *, thinking_suffix: bool = False, exact: bool = False) -> tuple[Literal['matched', 'model_missing', 'suffix_invalid'], str, str | None]` — Match an exact model id first, then an optional pi :thinking suffix.
  - `nearest_model_ids(model: str, entries: frozenset[str], limit: int = 5, *, qualify: bool = False) -> str` — Render the closest catalogue ids for a model refusal.
  - `add_verbosity_args(parser: argparse.ArgumentParser) -> None` — Add mutually-exclusive --quiet/-q and --verbose/-v flags to a parser.
  - `vprint(msg: str, *, verbose: bool, file: TextIO | None = None) -> None` — Print a diagnostic message when verbose mode is enabled.
  - `qprint(msg: str, *, quiet: bool, file: TextIO | None = None) -> None` — Print a message unless quiet mode is enabled.
  - `color_enabled(stream: object) -> bool` — Return whether ANSI codes should be emitted to ``stream``.
  - `preview(message: str, *, quiet: bool = False) -> None` — Print a dry-run preview line.
  - `get_logger(name: str, *, verbose: bool = False, quiet: bool = False) -> logging.Logger` — Return a stderr-only diagnostic logger, a structured complement to vprint.
  - `parse_utc_timestamp(value: object) -> datetime | None` — Parse an ISO timestamp and normalize it to an aware UTC datetime.
  - `read_regular_file_tail(path: Path, max_bytes: int) -> bytes` — Read at most ``max_bytes`` from a regular file without blocking.
  - `read_regular_file_head(path: Path, max_bytes: int) -> bytes` — Read at most ``max_bytes`` from the start of a regular file.
  - `append_jsonl(path: Path, record: dict[str, object], *, on_error: OnError = 'log', mode: int = 438, max_bytes: int | None = None) -> None` — Append one JSON record to ``path`` as a single JSONL line, opt-in failure reporting.
  - `atomic_write_bytes(path: Path, data: bytes, *, mode: int | None = None, follow_symlinks: bool = True) -> None` — Atomically replace ``path``'s whole content with ``data``.
  - `atomic_write_text(path: Path, text: str, *, mode: int | None = None, follow_symlinks: bool = True) -> None` — Atomically replace ``path``'s whole content with ``text``.
  - `redact_secrets(text: str, *, max_length: int = 200) -> str` — Mask secret-shaped substrings, then truncate to max_length.
  - `redacted_excerpt(text: str, *, max_chars: int = DEFAULT_EXCERPT_MAX_CHARS, head_chars: int = _EXCERPT_HEAD_CHARS) -> str` — Mask secrets, then bound ``text`` to ``max_chars`` keeping both ends.
  - `extract_version(first_line: str) -> str` — Extract a ``X.Y.Z`` version string from the first line of ``--version`` output.
  - `binary_version(binary: str, *, timeout: float = _VERSION_TIMEOUT_SECONDS, run_command: Callable[..., subprocess.CompletedProcess[str]] | None = None) -> str` — Run ``<binary> --version`` and return the extracted version string.
  - `run_git(args: Sequence[str], *, cwd: Path | str | None = None, timeout: float = GIT_DEFAULT_TIMEOUT_SECONDS, text: bool = True, env: Mapping[str, str] | None = None) -> subprocess.CompletedProcess[str] | subprocess.CompletedProcess[bytes] | None` — Run ``git <args>`` under a timeout and return the finished process.
  - `staged_git_diff(cwd: Path | str, *, base: str | None = None) -> bytes | None` — Read one combined raw and numstat snapshot of the staged index.
  - `parse_raw_numstat(output: bytes) -> tuple[list[tuple[str, str, str, str, str, str]], dict[str, int | None]]` — Read Git's NUL-delimited raw records and additions (None for binary).
  - `entry_kind(path: Path) -> str` — ``"absent"``, ``"dir"`` (a real directory) or ``"other"``, from one ``lstat``, so a symlink, dangling or not, is ``"other"``.
  - `find_powershell() -> str | None` — Locate powershell.exe or pwsh.exe on PATH or the WSL mounts, else None.
  - `state_dir() -> Path` — The XDG state base directory: $XDG_STATE_HOME, default ~/.local/state.
  - `timing_log_path() -> Path` — The timing log path: $XDG_STATE_HOME/agent-toolkit/timing.jsonl.
  - `timing_span(name: str, **fields: str | int) -> Iterator[dict[str, object]]` — Opt-in nested timings; callers must supply only fixed operational labels.
- Tested by: `test/test_adversarial_review.py`, `test/test_cli_common.py`, `test/test_guard_rails.py`, `test/test_guard_rails_git_layer.py`, `test/test_guard_rails_provenance.py`, `test/test_harness_discovery_check.py`, `test/test_herdr_remote_deploy.py`, `test/test_install.py`, `test/test_llm_backends.py`, `test/test_migration_lock_adoption.py`, `test/test_rename_transition.py`, `test/test_settings_seed.py`, `test/test_setup_check.py`, `test/test_standup.py`, `test/test_timing.py`, `test/test_to_tickets_runner.py`, `test/test_work_tracker.py`, `test/test_work_tracker_integration_merge.py`, `test/test_worktree.py`, `test/test_worktree_footer.py`, `test/test_worktree_provenance.py`

### `agent-scripts/copilot_author_model.py`

copilot_author_model.py — the model a Copilot CLI session is routed to.

- Installed at: `~/.agent-toolkit/scripts/copilot_author_model.py` (all harnesses)
- Entrypoint: executable, `#!/usr/bin/env python3`
- CLI (`argparse`): Print the model this Copilot CLI session is routed to, for --author-model.
- Environment: `COPILOT_AGENT_SESSION_ID`
- Explicit exit codes: `1`, `2`
- Failure states: `interrupted`, `unclassified`, `unresolved`, `usage`
- Depends on: `failure_contract.py`, `herdr_queue_runner.py`
- Exceptions:
  - `class ResolutionError(LookupError)` — The session's routed model could not be resolved, and why.
- Public classes:
  - `class ResolutionState(StrEnum)` — Why this session's routed model could not be resolved.
- Public functions:
  - `session_events_file() -> Path` — This session's own event log, via herdr_queue_runner's resolver.
  - `last_routed_model(path: Path) -> str` — ``path``'s latest model id, or raise why it has none.
- Tested by: `test/test_copilot_author_model.py`, `test/test_failure_contract.py`

### `agent-scripts/copilot_work_python.py`

Run the fixed set of toolkit scripts used by Copilot skills.

- Installed at: `~/.agent-toolkit/scripts/copilot-work-python` (all harnesses)
- Entrypoint: executable, `#!/usr/bin/env python3`
- CLI (`argparse`): Run the fixed set of toolkit scripts used by Copilot skills.
  - `--work-tracker-agent` — set WORK_TRACKER_AGENT=1 for work_tracker.py
  - `script` (choices computed at runtime)
- Filesystem constants:
  - `SCRIPTS_DIR = Path(__file__).resolve().parent`
- Depends on: `failure_contract.py`
- Tested by: `test/test_copilot_work_python.py`

### `agent-scripts/decision_registry.py`

decision_registry.py — promote settled grill decisions into the decision registry.

- Installed at: `~/.agent-toolkit/scripts/decision_registry.py` (all harnesses)
- Entrypoint: not executable, `#!/usr/bin/env python3`
- CLI (`argparse`): decision_registry.py — promote settled grill decisions into the decision registry.
  - `--quiet/-q`
  - `--verbose/-v`
  - `--data-dir` — grill session data directory (default: the toolkit data root's grill/)
  - `--apply` — write registry files (default: dry-run, prints only)
  - `--search` — search registry records for QUERY (space-separated keywords, AND-combined; a keyword also matches a former script name as a substring) and exit
  - `--backlog-slug` — with --search, also search <SLUG>.json (default: _global.json only)
  - `--include-superseded` — with --search, also match superseded records
  - `--json` — with --search, emit matching records as a JSON list instead of plain text
- Explicit exit codes: `1`, `2`
- Failure states: `interrupted`, `legacy-store`, `registry-path`, `registry-unreadable`, `session-damaged`, `unclassified`, `usage`
- Depends on: `agent_toolkit_paths.py`, `cli_common.py`, `failure_contract.py`, `grill.py`, `migration_lock.py`
- Exceptions:
  - `class RegistrySchemaError(ValueError)` — A decision registry file is unreadable, not the version-1 list shape, or a schema this pass doesn't understand.
- Public classes:
  - `class RegistryRecord(TypedDict, total=False)`
  - `class RegistryState(StrEnum)` — The failure states ``decision_registry.py`` can name in its footer.
  - `class Report(TypedDict)`
- Public functions:
  - `now_iso() -> str`
  - `build_decision_lookup(sessions: list[Session]) -> dict[DecisionKey, Decision]`
  - `load_registry_file(path: Path) -> list[RegistryRecord]` — Parse one registry file and enforce the version-1 container shape.
  - `registry_path(registry_dir: Path, backlog_slug: str | None) -> Path`
  - `matches_query(record: RegistryRecord, keywords: list[str]) -> bool` — True iff every keyword matches text or reasoning, literally or via a former script name (case-insensitive substring match).
  - `search_registry(registry_dir: Path, keywords: list[str], include_superseded: bool, backlog_slug: str | None = None) -> list[RegistryRecord]` — Search _global.json (plus <backlog_slug>.json if given) for matches.
  - `print_search_results(results: list[RegistryRecord], as_json: bool, quiet: bool = False, file: TextIO | None = None) -> None`
  - `anomaly_reason(decision: Decision) -> str`
  - `classify_decision(decision: Decision) -> str` — Classify one closed decision.
  - `needs_review_reason(decision: Decision) -> str` — Which NEEDS_REVIEW sub-condition fired, in priority order (for the breakdown).
  - `supersede_reason(record: RegistryRecord, lookup: dict[DecisionKey, Decision]) -> str | None` — Return why ``record`` should be superseded, or None if it's still valid.
  - `classify(sessions: list[Session], *, registry_dir: Path) -> Report` — Run the whole pass read-only: report what it *would* promote and supersede.
  - `promote(sessions: list[Session], *, registry_dir: Path) -> Report` — Run the pass and write every file it dirtied.
  - `print_report(report: Report, apply: bool, quiet: bool = False) -> None`
- Tested by: `test/test_decision_registry.py`, `test/test_decision_registry_footer.py`, `test/test_migration_lock_adoption.py`

### `agent-scripts/dev_status.py`

dev_status.py — forwarder to work_tracker.py, removed once every machine is switched.

- Installed at: `~/.agent-toolkit/scripts/dev_status.py` (all harnesses)
- Entrypoint: not executable, `#!/usr/bin/env python3`
- CLI: none (library module).
- Depends on: `work_tracker_impl.py`
- Tested by: nothing

### `agent-scripts/failure_contract.py`

Shared failure-state contract for agent-run scripts.

- Installed at: `~/.agent-toolkit/scripts/failure_contract.py` (all harnesses)
- Entrypoint: not executable, no shebang
- CLI: none (library module).
- Explicit exit codes: `1`
- Public classes:
  - `class SharedState(StrEnum)` — States shared across converted scripts, each with one canonical meaning.
  - `class FailureExit(SystemExit)` — Exit carrying a classified failure state; the wrapper prints its footer.
  - `class DeclaredResult(SystemExit)` — A nonzero exit that is an answer, not a failure: re-raised with no footer.
  - `class ContractArgumentParser(argparse.ArgumentParser)` — An ``ArgumentParser`` whose argument errors carry the usage state.
- Public functions:
  - `redact_markers(text: str, script: str) -> str` — Redact marker-like text so only :func:`print_footer` can emit a marker.
  - `print_footer(script: str, *, state: str, advice: str, fallback: bool) -> None` — Print the recovery step, then the one line that classifies the failure.
  - `print_migration_lock_refusal(script: str, message: str, *, state: SharedState, prefix: str | None = None) -> NoReturn` — Print a migration-lock refusal (message line + footer) and exit 75.
  - `shared_next_step_violations(advice: Mapping[str, str], *, allowed_groups: Sequence[Set[str]] = ()) -> list[frozenset[str]]` — Return the state groups (size ≥ 2) that share one next step undeclared.
  - `run_command(script: str, command: Callable[[], int | None], *, advice: Mapping[str, str], fallback_states: Set[str] = frozenset(), passthrough: tuple[type[BaseException], ...] = ()) -> None` — Run ``command``, printing exactly one failure footer on its failure.
- Tested by: `test/test_adversarial_review.py`, `test/test_decision_registry_footer.py`, `test/test_failure_contract.py`, `test/test_foreman_land.py`, `test/test_gen_interfaces.py`, `test/test_generator_failure_cli.py`, `test/test_grill_footer.py`, `test/test_herdr_queue_runner_footer.py`, `test/test_to_tickets_runner_footer.py`, `test/test_work_tracker_footer.py`, `test/test_work_tracker_footer_subprocess.py`, `test/test_worktree_footer.py`

### `agent-scripts/fault_checkpoint.py`

Named crash points for proving what a killed process leaves behind.

- Installed at: `~/.agent-toolkit/scripts/fault_checkpoint.py` (all harnesses)
- Entrypoint: not executable, no shebang
- CLI: none (library module).
- Public functions:
  - `checkpoint(name: str) -> None` — Die here by SIGKILL if the harness armed this checkpoint; else return.
- Tested by: `agent-scripts/test_fault_injection.py`, `test/test_fault_checkpoint.py`

### `agent-scripts/foreman_authority.py`

The operator's written grant for an unattended foreman run.

- Installed at: `~/.agent-toolkit/scripts/foreman_authority.py` (all harnesses)
- Entrypoint: not executable, `#!/usr/bin/env python3`
- CLI: none (library module).
- Depends on: `agent_toolkit_paths.py`, `cli_common.py`, `migration_lock.py`, `work_tracker_impl.py`, `worktree.py`
- Exceptions:
  - `class AuthorityError(RuntimeError)` — A grant that is absent, invalid, or does not cover the request.
- Public functions:
  - `foreman_dir() -> Path` — The foreman's data directory (handoffs, digests, grants, ledgers).
  - `validate_run(run: str) -> str` — ``run`` when it is a safe file-name stem; refuse anything else.
  - `record_path(run: str) -> Path` — Where the grant for ``run`` lives.
  - `load(run: str) -> dict[str, object]` — The validated record for ``run``, expired or not.
  - `grant(run: str, repo: str, actions: Iterable[str], expires: str, *, cost_cap_total: float, now: datetime | None = None) -> dict[str, object]` — Write the grant for ``run`` and return it.
  - `check(run: str, slug: str, actions: Iterable[str], *, now: datetime | None = None) -> dict[str, object]` — Return the record when it covers every action for ``slug``; else refuse.
  - `revoke(run: str) -> Path` — Delete the grant for ``run``; refuse when there is none.
- Tested by: `test/test_foreman_authority.py`, `test/test_migration_lock_adoption.py`

### `agent-scripts/foreman_land.py`

foreman_land.py — the foreman's landing, mutant and staged-size checks.

- Installed at: `~/.agent-toolkit/scripts/foreman_land.py` (all harnesses)
- Entrypoint: not executable, `#!/usr/bin/env python3`
- CLI (`argparse`): The foreman's landing, mutant and staged-size checks.
  - `--quiet/-q`
  - `--verbose/-v`
- Subcommands:
  - `land <slug> --sha <reviewed> --agent <agent> --pane <pane> --coverage <file> --verifier-token-file <file> [--evidence <cmd>] [--worktree <path>]` — land a reviewed item
    - `--sha` (required)
    - `--agent` (required)
    - `--pane` (required)
    - `--coverage` (required)
    - `--verifier-token-file` (required)
    - `--worktree` — item worktree; land against its repository, not the caller's
  - `mutants --worktree <path> --tests <file> --mutant <MUTANT> [--runner {pytest,bun}] [--staged]` — run a mutation check
    - `--worktree` (required)
    - `--tests` (required)
    - `--mutant` (required)
    - `--runner` — test runner (default: bun lockfile present and no .venv/bin/python, else pytest) (choices: pytest, bun)
    - `--staged` — test the staged index instead of refusing a dirty worktree
  - `size-check --worktree <path> --budget <file> --budget-sha256 <digest> [--expect-fingerprint <digest>]` — measure staged additions against the brief
    - `--worktree` (required)
    - `--budget` (required)
    - `--budget-sha256` (required)
    - `--expect-fingerprint` — refuse if the staged report has changed
  - `checks --worktree <path>` — run the repository's declared landing checks
    - `--worktree` (required)
- Filesystem constants:
  - `_SCRIPTS_DIR = Path(__file__).resolve().parent`
- Explicit exit codes: `1`, `2`
- Failure states: `approve-failed`, `baseline-failed`, `branch-delete-failed`, `check-failed`, `close-failed`, `coverage-mismatch`, `evidence-failed`, `gate-pass-failed`, `interrupted`, `invalid-size-budget`, `item-unready`, `malformed-declaration`, `merge-failed`, `mutant-timeout`, `provenance-unverified`, `push-failed`, `repo-not-allowed`, `report-unreadable`, `review-failed`, `run-not-recorded`, `run-outcome-unknown`, `run-refused`, `run-result-unreadable`, `runner-missing`, `size-snapshot-changed`, `size-snapshot-unreadable`, `snapshot-failed`, `unclassified`, `usage`, `verifier-token-invalid`, `worktree-dirty`, `worktree-remove-failed`, `wrong-checkout`
- Depends on: `agent_toolkit_paths.py`, `cli_common.py`, `failure_contract.py`, `guard_rails.py`, `migration_lock.py`, `work_tracker_impl.py`, `worktree_provenance.py`
- Public classes:
  - `class LandState(StrEnum)` — Failure states for ``land``'s step boundary.
  - `class MutantState(StrEnum)` — Failure states for ``mutants``'s script-level boundary.
  - `class SizeState(StrEnum)`
  - `class ChecksState(StrEnum)` — Failure states for ``checks``'s script-level boundary.
  - `class ToolPaths` — Executable paths ``land`` shells out to, injectable for tests.
- Public functions:
  - `default_tool_paths() -> ToolPaths`
  - `foreman_dir() -> Path`
  - `land(*, slug: str, sha: str, agent: str, pane: str, coverage_path: Path, verifier_token_file: str, evidence: list[str], worktree: Path | None = None, tool_paths: ToolPaths | None = None, cwd: Path | None = None, quiet: bool = False) -> None` — Land a reviewed item; raises ``FailureExit`` on the first failed step.
  - `mutants(*, worktree: Path, tests: list[str], mutants: list[tuple[str, str, str]], python: Path | None = None, runner: str | None = None, bun: Path | None = None, staged: bool = False) -> list[tuple[str, bool, str]]` — Run a mutation check; returns [(file, caught, reason), ...].
  - `build_parser() -> argparse.ArgumentParser`
- Subcommand handlers: `cmd_land`, `cmd_checks`, `cmd_mutants`, `cmd_size_check`
- Tested by: `test/test_failure_contract.py`, `test/test_foreman_land.py`, `test/test_migration_lock_adoption.py`

### `agent-scripts/foreman_queue.py`

Pick an unattended foreman run's next items, and keep its per-run ledger.

- Installed at: `~/.agent-toolkit/scripts/foreman_queue.py` (all harnesses)
- Entrypoint: not executable, `#!/usr/bin/env python3`
- CLI: none (library module).
- Depends on: `cli_common.py`, `foreman_authority.py`, `migration_lock.py`, `work_tracker_impl.py`, `worktree.py`
- Exceptions:
  - `class QueueError(RuntimeError)` — A pick or ledger request that cannot be answered with certainty.
  - `class LedgerError(QueueError)` — A ledger that cannot be read or parsed.
- Public functions:
  - `ledger_path(run: str) -> Path` — Where ``run``'s park ledger lives.
  - `record_coordinator(run: str, session_id: str | None) -> None` — Make ``session_id`` the latest coordinator of ``run``, when known.
  - `coordinated_runs(session_id: str) -> list[str]` — Runs whose coordinator is ``session_id``; unreadable files never hide a match.
  - `park(run: str, slug: str, reason: str) -> None` — Record that ``slug`` is parked in ``run``, and why.
  - `unpark(run: str, slug: str) -> None` — Release a parked ``slug``; refuse when it is not parked.
  - `parked(run: str) -> dict[str, str]` — Each slug currently parked in ``run``, with its park reason.
  - `members(run: str) -> list[str]` — The items in ``run`` in add order (a remove then re-add moves it last).
  - `add(run: str, slugs: Sequence[str]) -> list[str]` — Record ``slugs`` as members of ``run``, in order; return the membership.
  - `remove(run: str, slugs: Sequence[str]) -> list[str]` — Remove ``slugs`` from ``run`` and return the membership.
  - `all_members() -> set[str]` — Every slug that is a member of any run's ledger.
  - `mapped_test_files(root: Path, path: Path) -> set[Path]` — The test files a ``.py`` path under ``root`` maps to (see module doc).
  - `conflict_keys(item: Mapping[str, object], root: Path) -> set[tuple[str, str]]` — What ``item`` would hold while running: paths, mapped tests, tags.
  - `next_items(run: str, repo: str, running: Sequence[str], *, limit: int = 1) -> dict[str, object]` — The next items to launch in ``run`` for ``repo``, and why others wait.
- Tested by: `test/test_foreman_queue.py`, `test/test_foreman_watch_check.py`, `test/test_migration_lock_adoption.py`

### `agent-scripts/foreman_watch_check.py`

Claude Stop / Copilot agentStop hook: warn about a busy, unwatched run.

- Installed at: `~/.agent-toolkit/scripts/foreman_watch_check.py` (all harnesses)
- Entrypoint: not executable, `#!/usr/bin/env python3`
- CLI (`argparse`): Warn about a busy, unwatched run.
  - `--quiet/-q`
  - `--verbose/-v`
- Depends on: `cli_common.py`, `foreman_queue.py`, `herdr_queue_runner.py`
- Public functions:
  - `inspect(run: str, runner: ModuleType) -> str | None` — One run's warning, or None when armed or without a running worker.
  - `decide(hook_input: object) -> dict[str, str] | None` — The block decision for this hook input, or None to stay silent.
- Tested by: `test/test_foreman_watch_check.py`

### `agent-scripts/gen_adversarial_review.py`

gen_adversarial_review.py — regenerate the adversarial-review skill copies (one per harness, named in HARNESS_TABLE) from one canonical template.

- Installed at: `~/.agent-toolkit/scripts/gen_adversarial_review.py` (all harnesses)
- Entrypoint: not executable, `#!/usr/bin/env python3`
- CLI (`argparse`): regenerate the adversarial-review skill copies from one template
  - `--quiet/-q`
  - `--verbose/-v`
  - `--check` — exit 1 (with diffs on stderr) if any copy, the contract shape, or a guard phrase is stale
  - `--stdout` — print the rendered copies, write nothing
  - `--repo-root` — repository root (default: inferred from this script's path)
- Explicit exit codes: `1`, `2`
- Failure states: `contract-invalid`, `interrupted`, `missing-template`, `render-invalid`, `stale`, `unclassified`, `usage`
- Depends on: `cli_common.py`, `failure_contract.py`, `harness_spec.py`
- Public classes:
  - `class GeneratorState(StrEnum)` — Classified adversarial-review generator failures.
  - `class HarnessParams` — One harness's frontmatter block plus its body placeholder values.
- Public functions:
  - `is_native_tool(params: HarnessParams) -> bool` — Return True for a harness that reaches the script through Pi's tool.
  - `render_flag(marker_body: str, params: HarnessParams) -> str` — Render one `{{FLAG:...}}` marker body for ``params``'s harness.
  - `substitutions(params: HarnessParams) -> dict[str, str]` — Map each `{{TOKEN}}` in the template to this harness's value.
  - `apply_placeholders(text: str, values: dict[str, str]) -> str` — Replace every `{{TOKEN}}` in ``text`` with its harness-specific value.
  - `validate_template_markers(template_text: str) -> None` — Raise ``ValueError`` for a malformed or unknown ``{{`` opener.
  - `render_body(template_text: str, params: HarnessParams) -> str` — Render one harness's body: substitute placeholders, then reflow prose.
  - `render_file(template_text: str, relpath: str, params: HarnessParams) -> str` — Render one harness's complete file: frontmatter, marker, body.
  - `render_all(repo_root: Path) -> dict[str, str]` — Render every harness's file, keyed by its repo-relative output path.
  - `check_contract_shape(repo_root: Path, template_text: str) -> list[str]` — Return problems where a CONTRACT_TOKENS entry is missing from the template.
  - `check_row_comments(repo_root: Path) -> list[str]` — Return problems where a HARNESS_TABLE keyword argument has no comment on the line immediately above it.
  - `default_repo_root() -> Path` — Return the repo root inferred from this script's real location.
- Tested by: `test/test_gen_adversarial_review.py`

### `agent-scripts/gen_hooks.py`

gen_hooks.py — compile lifecycle hooks across Claude, Copilot, and agy.

- Installed at: `~/.agent-toolkit/scripts/gen_hooks.py` (all harnesses)
- Entrypoint: not executable, `#!/usr/bin/env python3`
- CLI (`argparse`): Compile lifecycle hooks across Claude, Copilot, and agy from harness_spec.py.
  - `--check` — exit 1 if any target file differs from compiled output
  - `--stdout` — print rendered output to stdout and write nothing
  - `--repo-root` — repository root directory (default: parent of agent-scripts/)
  - `--quiet/-q`
  - `--verbose/-v`
- Explicit exit codes: `1`, `2`
- Failure states: `interrupted`, `stale`, `unclassified`, `usage`
- Depends on: `cli_common.py`, `failure_contract.py`, `harness_spec.py`
- Public classes:
  - `class HookState(StrEnum)` — Hook generator failure states.
- Public functions:
  - `compile_hooks(repo_root: Path) -> dict[Path, str]` — Compile declarative hook manifests into target file contents.
- Tested by: `test/test_gen_hooks.py`, `test/test_gen_permissions.py`

### `agent-scripts/gen_interfaces.py`

gen_interfaces.py — regenerate INTERFACES.md mechanically from the sources.

- Installed at: `~/.agent-toolkit/scripts/gen_interfaces.py` (all harnesses)
- Entrypoint: not executable, `#!/usr/bin/env python3`
- CLI (`argparse`): regenerate INTERFACES.md from the harness sources
  - `--quiet/-q`
  - `--verbose/-v`
  - `--check` — exit 3 (with a report on stderr) if a doc's shown command example no longer matches its script, a script's contract fingerprint drifted, or a failure-state declaration or handler is unreadable; else exit 1 if the file on disk is stale
  - `--stdout` — print the document, write nothing
  - `--update-fingerprints` — recompute and record every in-scope script's contract fingerprint in contract_fingerprints.json, accepting its current behavior as the new baseline — run this only after re-reading the --check diff, never blind
  - `--repo-root` — repository root (default: inferred from this script's path)
  - `--output`
- Explicit exit codes: `1`, `2`, `3`
- Failure states: `contract-changed`, `doc-example-invalid`, `handler-unmatched`, `interrupted`, `invalid-root`, `stale`, `unclassified`, `usage`
- Depends on: `cli_common.py`, `failure_contract.py`, `harness_spec.py`
- Public classes:
  - `class InterfaceState(StrEnum)` — Failures reported by the interface inventory CLI.
  - `class CliArgument` — One ``add_argument`` call, reduced to what a reader needs.
  - `class Subcommand` — One ``add_parser`` call and the arguments attached to it.
  - `class CliSpec` — The argparse surface of a module.
  - `class ApiSymbol` — A public module-level function or class.
  - `class LinkTarget` — One ``links.toml`` destination for a repo file, plus the gates on it.
  - `class DeclaredState` — One failure state a converted script declares, plus its fallback flag.
  - `class ModuleInterface` — Everything statically known about one Python module.
  - `class HelperSpec` — A module function that adds arguments to a parser passed as its first arg.
  - `class DocInvocation` — One doc's code-span example of running a target script.
  - `class DriftProblem` — One doc invocation using a subcommand/flag the script doesn't have.
  - `class FingerprintProblem` — One contract-fingerprint failure for ``--check`` to report.
- Public functions:
  - `first_paragraph(text: str | None) -> str` — Collapse the first blank-line-delimited paragraph of ``text`` to one line.
  - `first_sentence(text: str | None) -> str | None` — Return the first sentence of ``text``, or ``None`` when it is empty.
  - `attr_path(node: ast.expr) -> str` — Render a dotted attribute/name expression, or ``""`` for anything else.
  - `literal_str(node: ast.expr | None, bindings: dict[str, str]) -> str | None` — Resolve ``node`` to a string, substituting ``bindings`` for bare names.
  - `literal_scalar(node: ast.expr | None) -> str | None` — Render a simple constant (str/int/float/bool/None) for display.
  - `literal_sequence(node: ast.expr | None) -> list[str] | None` — Render a literal list/tuple of constants, or ``None`` if it is dynamic.
  - `keyword_map(call: ast.Call) -> dict[str, ast.expr]` — Return the call's keyword arguments as a name -> node mapping.
  - `linear_statements(body: Sequence[ast.stmt]) -> Iterator[ast.stmt]` — Yield statements in source order, descending into blocks but not defs.
  - `render_signature(node: ast.FunctionDef | ast.AsyncFunctionDef) -> str` — Render ``def`` as a one-line signature with annotations intact.
  - `render_arg(arg: ast.arg, default: ast.expr | None) -> str` — Render a single parameter with its annotation and default.
  - `render_class(node: ast.ClassDef) -> str` — Render a class header, bases included.
  - `is_exception(node: ast.ClassDef) -> bool` — Report whether a class derives from something named like an exception.
  - `parser_subclasses(tree: ast.Module) -> set[str]` — Return module-level class names that subclass ``ArgumentParser``.
  - `is_parser_constructor(node: ast.expr, subclasses: set[str]) -> bool` — Report whether ``node`` constructs an :class:`argparse.ArgumentParser`.
  - `collect_parser_helpers(tree: ast.Module) -> dict[str, HelperSpec]` — Find functions whose first parameter is a parser they add arguments to.
  - `helper_bindings(spec: HelperSpec, call: ast.Call) -> dict[str, str]` — Bind a helper's parameters to the literal values at one call site.
  - `build_argument(call: ast.Call, bindings: dict[str, str]) -> CliArgument | None` — Turn one ``add_argument`` call into a displayable argument record.
  - `extract_cli(tree: ast.Module, module_doc: str) -> CliSpec | None` — Extract the argparse surface, or ``None`` when the module has no CLI.
  - `leaf_subcommand_paths(subcommands: list[Subcommand]) -> set[tuple[str, ...]]` — Return the paths with no other subcommand nested under them.
  - `match_leaf_handlers(tree: ast.Module, cli: CliSpec) -> tuple[dict[tuple[str, ...], str], list[tuple[str, ...]]]` — Match every leaf subcommand to its ``cmd_<path>`` handler's docstring.
  - `fingerprint_lines(cli: CliSpec, leaf_docstrings: dict[tuple[str, ...], str], module_purpose: str, exit_codes: list[int], failure_states: Sequence[DeclaredState] = ()) -> list[str]` — Render a script's behavior-carrying CLI surface as sorted, diffable lines.
  - `state_fingerprint_lines(exit_codes: Sequence[int], failure_states: Sequence[DeclaredState]) -> list[str]` — Fingerprint a converted script's states and exit codes only (no CLI model).
  - `render_declared_states(states: Sequence[DeclaredState]) -> list[str]` — Render declared states as sorted Markdown labels, fallback states marked.
  - `extract_env_vars(tree: ast.Module) -> list[str]` — Collect the environment variable names the module reads.
  - `extract_declared_states(tree: ast.Module) -> tuple[list[DeclaredState], str | None]` — Return a converted script's declared failure states, or an error string.
  - `extract_exit_codes(tree: ast.Module) -> list[int]` — Collect the literal integer codes a module exits with.
  - `extract_path_constants(tree: ast.Module) -> list[str]` — Collect module-level uppercase constants that name a filesystem location.
  - `extract_internal_imports(tree: ast.Module, siblings: set[str]) -> list[str]` — Collect imports that resolve to sibling modules in the same directory.
  - `extract_api(tree: ast.Module, cli: CliSpec | None) -> tuple[list[ApiSymbol], list[ApiSymbol], list[ApiSymbol], list[str]]` — Split module-level public definitions into exceptions/classes/functions.
  - `uses_raw_argv(tree: ast.Module) -> bool` — Report whether the module reads ``sys.argv`` directly.
  - `link_gates(entry: dict[str, object]) -> list[str]` — Render one links.toml entry's harness/platform/profile conditions.
  - `load_link_table(repo_root: Path) -> LinkTable` — Map each repo-relative source in links.toml to its symlink destinations.
  - `render_link_targets(targets: list[LinkTarget]) -> str` — Render a source's install destinations as one comma-joined phrase.
  - `read_frontmatter(path: Path) -> dict[str, str]` — Read a markdown file's leading ``---`` frontmatter as flat key/value pairs.
  - `find_tests(module: Path, repo_root: Path) -> list[str]` — Find test modules covering ``module``, by filename and by import.
  - `resolve_script_source(path: Path) -> tuple[Path, str]` — Resolve the source that documents ``path``, following a thin launcher.
  - `analyze_module(path: Path, repo_root: Path, siblings: set[str], links: LinkTable) -> ModuleInterface` — Parse one script and collect every statically visible interface fact.
  - `inline(text: str) -> str` — Flatten text to a single line safe to drop into a markdown bullet.
  - `render_cli(module: ModuleInterface, lines: list[str]) -> None` — Append the CLI section for one module.
  - `render_notes(argument: CliArgument) -> str` — Render an argument's help text and parenthesised extras, if any.
  - `render_module(module: ModuleInterface) -> list[str]` — Render one module's full section.
  - `render_command_matrix(repo_root: Path, links: LinkTable) -> list[str]` — Render the per-harness workflow-availability matrix.
  - `is_generated_artifact(relpath: str) -> bool` — Report whether a path is build output or a dotfile rather than a source.
  - `tracked_files(repo_root: Path) -> set[str] | None` — Return every git-tracked path under ``repo_root``, or None if unavailable.
  - `render_assets(repo_root: Path, links: LinkTable, tracked: set[str] | None = None) -> list[str]` — Render the non-Python, non-skill harness assets and where they install.
  - `discover_doc_paths(repo_root: Path) -> list[Path]` — Return every skill/command doc across all registry harnesses, sorted.
  - `code_regions(text: str) -> list[str]` — Return every inline code span and fenced code block's inner text.
  - `tokenize_invocation_line(line: str) -> list[str]` — Shell-tokenize one line, after stripping argparse-usage brackets.
  - `invocation_tokens(tokens: list[str], script_basename: str) -> list[str] | None` — Return the token stream starting at ``script_basename``, or None.
  - `find_invocations(doc_paths: Sequence[Path], repo_root: Path, script_basename: str) -> list[DocInvocation]` — Scan every doc for code-span invocations of ``script_basename``.
  - `flag_takes_value(argument: CliArgument) -> bool` — Report whether ``argument`` consumes a following token as its value.
  - `validate_invocation(cli: CliSpec, tokens: list[str]) -> list[str]` — Walk one invocation's tokens against ``cli``; return problem strings.
  - `check_doc_drift(repo_root: Path, modules: Sequence[ModuleInterface]) -> tuple[list[DriftProblem], dict[str, dict[str, bool]]]` — Validate every doc's shown invocations against each module's ``CliSpec``.
  - `render_doc_drift_section(coverage: dict[str, dict[str, bool]]) -> list[str]` — Render the per-script per-doc coverage summary, sorted for determinism.
  - `load_contract_fingerprints(repo_root: Path) -> dict[str, list[str]]` — Read ``contract_fingerprints.json``, treating anything unreadable as empty.
  - `load_repo_modules(repo_root: Path, links: LinkTable) -> list[ModuleInterface]` — Parse every shared script under ``SCRIPTS_DIR`` into a ``ModuleInterface``.
  - `check_contract_fingerprints(repo_root: Path, modules: Sequence[ModuleInterface], coverage: dict[str, dict[str, bool]]) -> list[FingerprintProblem]` — Check every in-scope script's live fingerprint against the recorded one.
  - `write_contract_fingerprints(repo_root: Path) -> dict[str, list[str]]` — Recompute and write ``contract_fingerprints.json`` for ``--update-fingerprints``.
  - `extract_skill_mentions(source: Path, names: Sequence[str]) -> list[str]` — Return which other skill names this skill's own file text mentions.
  - `render_skill_graph_section(repo_root: Path) -> list[str]` — Render which skill mentions which other skills, by name, in its own text.
  - `build_document(repo_root: Path) -> str` — Build the complete INTERFACES.md text for ``repo_root``.
  - `build_document_and_drift(repo_root: Path) -> tuple[str, list[DriftProblem], list[FingerprintProblem]]` — Build INTERFACES.md text alongside the doc-drift and fingerprint problems.
  - `anchor(relpath: str) -> str` — Return the GitHub heading anchor for a module section.
  - `render_shared_helpers_pointer(modules: Sequence[ModuleInterface]) -> str | None` — Render the one-line pointer to the shared-helpers module, if it is here.
  - `default_repo_root() -> Path` — Return the repo root inferred from this script's real location.
- Subcommand handlers: `cmd_function_name`
- Tested by: `test/test_gen_interfaces.py`, `test/test_gen_skills.py`, `test/test_harness_spec.py`, `test/test_permission_matrix.py`, `test/test_work_tracker_tool_action_coverage.py`

### `agent-scripts/gen_keybinds.py`

Regenerate the opencode leader-chord table in the parity doc from an opencode binary.

- Installed at: `~/.agent-toolkit/scripts/gen_keybinds.py` (all harnesses)
- Entrypoint: not executable, `#!/usr/bin/env python3`
- CLI (`argparse`): Regenerate the opencode leader-chord table in the parity doc.
  - `--check` — exit 1 if the committed table is stale, 2 if it cannot be checked
  - `--binary` — read this opencode binary instead of PATH's
  - `--fetch-pinned` — download the pinned release with npm pack and read that (what CI runs)
  - `--fetch-latest` — with --check: compare against the newest release (npm latest of @opencode/cli) instead of the pin
  - `--allow-unpinned` — with --check: compare against a binary that is not the pinned release
- Filesystem constants:
  - `REPO_ROOT = Path(__file__).resolve().parent.parent`
  - `PARITY_DOC = REPO_ROOT / 'opencode' / 'CLAUDE_CODE_PARITY.md'`
  - `PACKAGE_JSON = REPO_ROOT / 'opencode' / 'package.json'`
- Explicit exit codes: `1`, `2`
- Failure states: `binary-unavailable`, `extraction-failed`, `fetch-unavailable`, `interrupted`, `stale`, `unclassified`, `unpinned`, `unpinned-drift`, `usage`
- Depends on: `failure_contract.py`, `harness_spec.py`
- Exceptions:
  - `class KeybindExtractionError(RuntimeError)` — The opencode keybind table could not be read with confidence.
- Public classes:
  - `class KeybindState(StrEnum)` — Keybind generator failure states.
- Public functions:
  - `pinned_version(package_json: Path) -> str` — The pinned opencode release: the ``@opencode/plugin`` devDependency.
  - `opencode_version(binary: Path) -> str` — The binary's reported version; raises unless it ran and printed one.
  - `fetch_pinned_binary(version: str, dest: Path) -> Path` — Download the pinned release's binary for this platform into ``dest``.
  - `latest_version() -> str` — The newest opencode release: the ``latest`` npm dist-tag of the CLI package.
  - `leader_chords(binary: Path) -> dict[str, list[str]]` — Map each leader-chord token to the keybind names that own it.
  - `render_block(chords: dict[str, list[str]]) -> str` — The markdown table body, without the surrounding anchors.
  - `current_block(text: str) -> str` — The block currently committed between the anchors.
  - `splice_block(text: str, body: str) -> str` — Return ``text`` with the anchored region replaced by ``body``.
- Tested by: `test/test_gen_keybinds.py`

### `agent-scripts/gen_permissions.py`

gen_permissions.py — compile the shared bash-permission matrix into every seed.

- Installed at: `~/.agent-toolkit/scripts/gen_permissions.py` (all harnesses)
- Entrypoint: not executable, `#!/usr/bin/env python3`
- CLI (`argparse`): Compile permission_matrix.py into the Claude, opencode, Pi and Codex seeds.
  - `--check` — exit 1 if any target differs from compiled output
  - `--stdout` — print rendered targets and write nothing
  - `--audit-live` — read-only: compare live Claude/opencode/Codex rules to the seeds
  - `--home` — home directory whose live configs --audit-live reads (default: $HOME)
  - `--repo-root` — repository root directory (default: parent of agent-scripts/)
  - `--quiet/-q`
  - `--verbose/-v`
- Explicit exit codes: `1`, `2`
- Failure states: `generation-invalid`, `interrupted`, `stale`, `unclassified`, `usage`
- Depends on: `cli_common.py`, `failure_contract.py`, `permission_matrix.py`
- Exceptions:
  - `class GenerationError(Exception)` — A target cannot be rendered safely; nothing is written.
- Public classes:
  - `class PermissionState(StrEnum)` — Permission generator failure states.
- Public functions:
  - `to_glob(pattern: str) -> str` — Neutral pattern -> glob for targets whose only wildcard is ``*``.
  - `emit_claude(rules: dict[Tier, tuple[str, ...]]) -> dict[str, list[str]]` — Claude ``permissions`` lists (precedence is deny>ask>allow by design).
  - `emit_opencode(rules: dict[Tier, tuple[str, ...]]) -> dict[str, str]` — opencode ``permission.bash``: last match wins, so allow < ask < deny.
  - `emit_pi_region(rules: dict[Tier, tuple[str, ...]]) -> str` — The text between (and including) the permission-gate.ts anchors.
  - `splice_region(text: str, region: str, *, where: str) -> str` — Replace the single anchored region in ``text`` with ``region``.
  - `codex_tokens(pattern: str) -> list[str] | None` — Neutral pattern -> Codex argv prefix, or ``None`` when unrepresentable.
  - `codex_rules_for(rules: dict[Tier, tuple[str, ...]]) -> list[tuple[tuple[str, ...], str]]` — Compile one target's neutral rules into Codex ``(prefix, decision)`` pairs.
  - `emit_codex(pairs: list[tuple[tuple[str, ...], str]]) -> str` — The whole codex/rules/agent-toolkit.rules file.
  - `expand_codex_paths(text: str, home: Path) -> str` — Rewrite the ``~/`` pattern literals in a rendered Codex seed for ``home``.
  - `compile_permissions(repo_root: Path) -> dict[Path, str]` — Render every target; raises GenerationError on an invalid matrix or target.
  - `scan_command(command: str) -> tuple[list[str], bool, bool]` — Quote-aware split into segments, as Pi's scanCommand does.
  - `claude_match(command: str, glob: str) -> bool` — Claude Code's documented Bash-rule glob (code.claude.com/docs/en/permissions).
  - `claude_verdict(perms: dict[str, object], command: str) -> str` — Rules-only Claude verdict: deny > ask > allow per segment, default ask.
  - `opencode_match(command: str, pattern: str) -> bool` — Transcription of opencode's ``Wildcard.match`` (binary 0.0.0-dev-202609250015).
  - `opencode_verdict(bash: dict[str, object], command: str) -> str` — opencode verdict: the last matching ``permission.bash`` entry, per segment.
  - `codex_verdict(pairs: list[tuple[tuple[str, ...], str]], command: str) -> str` — Codex verdict: the most restrictive matching argv prefix, per segment.
  - `audit_live(repo_root: Path, home: Path) -> tuple[int, list[str]]` — Compare live Claude/opencode/Codex rules to the generated seeds.
  - `audit_codex(home: Path, seed_text: str) -> tuple[bool, list[str]]` — Compare the live Codex rules file to the home-expanded seed.
- Tested by: `test/test_gen_permissions.py`, `test/test_install.py`, `test/test_permission_matrix.py`, `test/test_settings_seed_drift_check.py`

### `agent-scripts/gen_shell_completion.py`

Generate a zsh `#compdef` completion file for a harness CLI.

- Installed at: `~/.agent-toolkit/scripts/gen_shell_completion.py` (all harnesses)
- Entrypoint: not executable, `#!/usr/bin/env python3`
- CLI (`argparse`): Generate a zsh `#compdef` completion file for a harness CLI.
  - `--quiet/-q`
  - `--verbose/-v`
  - `--harness` — harness to generate a completion for, or 'all' (choices computed at runtime; required)
  - `--out` — output path (only valid for a single harness)
  - `--stdout` — print to stdout instead of writing
- Filesystem constants:
  - `DEFAULT_OUT_DIR = Path.home() / '.zsh/completions'`
- Explicit exit codes: `1`, `2`
- Failure states: `cli-unavailable`, `interrupted`, `invalid-options`, `native-invalid`, `unclassified`, `usage`
- Depends on: `cli_common.py`, `failure_contract.py`, `harness_spec.py`
- Public classes:
  - `class CompletionState(StrEnum)` — Completion generator failure states.
  - `class HarnessAdapter`
  - `class Option`
  - `class Node`
- Public functions:
  - `run_help(cli: str, path: list[str], *, verbose: bool = False) -> str`
  - `run_goflag_subcommand_help(cli: str, name: str, *, verbose: bool = False) -> str`
  - `collect_sections(text: str) -> dict[str, list[str]]`
  - `parse_options(lines: list[str]) -> list[Option]`
  - `parse_commands(lines: list[str], *, strip_cli: str | None = None) -> list[tuple[str, list[str], str]]` — Return list of (primary_name, aliases, description).
  - `is_dir_option(opt: Option) -> bool`
  - `is_file_option(opt: Option) -> bool`
  - `help_matches_path(cli: str, text: str, path: tuple[str, ...]) -> bool` — Check that the help output's `Usage:` line reflects the path we asked for.
  - `build_tree(cli: str, path: tuple[str, ...], seen: set[tuple[str, ...]], *, verbose: bool = False) -> Node`
  - `collect_goflag_sections(text: str, *, is_root: bool) -> dict[str, list[str]]` — Split go-flag `--help`/`help <name>` output into Flags/Commands blocks.
  - `build_tree_goflag(cli: str, *, verbose: bool = False) -> Node` — Build a 2-level-deep tree: root flags/subcommands, one level of
  - `run_native_passthrough(spec: HarnessAdapter, *, verbose: bool = False, raise_unavailable: bool = False) -> str | None`
  - `option_label(opt: Option) -> str`
  - `esc_desc(s: str) -> str`
  - `format_option(opt: Option) -> str`
  - `sanitize(path: tuple[str, ...]) -> str`
  - `needs_function(node: Node) -> bool`
  - `emit_zsh(root: Node, cli: str) -> str`
  - `generate(spec: HarnessAdapter, *, verbose: bool = False, raise_unavailable: bool = False) -> str | None`
- Tested by: `test/test_gen_shell_completion.py`, `test/test_generator_failure_cli.py`, `test/test_harness_spec.py`

### `agent-scripts/gen_skills.py`

gen_skills.py — regenerate the generated skill copies (every skill in `SKILLS`) from one template per skill, plus a shared per-harness capability table. Each skill covers the harnesses listed for it in `SKILL_HARNESSES`: most cover every harness in `harness_spec.ALL_NAMES`; foreman covers only claude/copilot — see AGENTS.md's "Harness maintenance tiers" section.

- Installed at: `~/.agent-toolkit/scripts/gen_skills.py` (all harnesses)
- Entrypoint: not executable, `#!/usr/bin/env python3`
- CLI (`argparse`): regenerate the dashboard/grill-me/backlog-item/make-skill copies from one template per skill
  - `--quiet/-q`
  - `--verbose/-v`
  - `--check` — exit 1 (with diffs on stderr) if any copy is stale
  - `--stdout` — print the rendered copies, write nothing
  - `--repo-root` — repository root (default: inferred from this script's path)
- Explicit exit codes: `1`, `2`
- Failure states: `interrupted`, `invalid-override`, `missing-template`, `stale`, `unclassified`, `usage`
- Depends on: `cli_common.py`, `copilot_work_python.py`, `failure_contract.py`, `gen_skills_params.py`, `harness_spec.py`
- Public classes:
  - `class SkillState(StrEnum)` — Classified failures from the skill generator.
- Public functions:
  - `template_path_for(skill: str, harness: str) -> str` — Return the template path this (skill, harness) pair renders from.
  - `output_path_for(skill: str, harness: str) -> str` — Return the repo-relative file this (skill, harness) pair renders to.
  - `do_not_edit_marker(skill: str, harness: str) -> str` — Return this (skill, harness) pair's marker, naming its real template.
  - `capability_tokens(harness: str) -> dict[str, str]` — Map the shared capability facts to the `{{TOKEN}}` names templates use.
  - `apply_placeholders(text: str, values: dict[str, str]) -> str` — Replace every `{{TOKEN}}` in ``text`` with its harness-specific value.
  - `render_body(template_text: str, values: dict[str, str]) -> str` — Render one harness's body: substitute placeholders, no reflow.
  - `rewrite_copilot_script_calls(text: str) -> str` — Rewrite standard toolkit script invocations to ``copilot-work-python``.
  - `render_one(skill: str, harness: str, template_text: str, params: dict) -> str` — Render one (skill, harness) pair's complete file.
  - `render_all(repo_root: Path, skill_params: dict[str, dict[str, dict]]) -> dict[str, str]` — Render every (skill, harness) pair, keyed by its repo-relative output path.
  - `default_repo_root() -> Path` — Return the repo root inferred from this script's real location.
- Tested by: `test/test_gen_skills.py`, `test/test_generator_failure_cli.py`, `test/test_harness_spec.py`, `test/test_slug_check_hook.py`

### `agent-scripts/gen_skills_params.py`

gen_skills_params.py — per-(skill, harness) content tables for gen_skills.py.

- Installed at: `~/.agent-toolkit/scripts/gen_skills_params.py` (all harnesses)
- Entrypoint: not executable, no shebang
- CLI: none (library module).
- Depends on: `harness_spec.py`
- Public functions:
  - `edit_root(relpath: str) -> str` — Return self-contained "where to edit this file" markdown.
  - `symlink_cmd(relpath: str, dest: str) -> str` — Return a self-contained, copy-pasteable `ln -s` command.
  - `probe_add_dir() -> str` — Return the bare --add-dir flag argument for claude's headless probe.
- Tested by: `test/test_gen_skills.py`

### `agent-scripts/grill.py`

grill.py — grill-me session state CLI. All session mutations go through here.

- Installed at: `~/.agent-toolkit/scripts/grill.py` (all harnesses)
- Entrypoint: not executable, `#!/usr/bin/env python3`
- CLI (`argparse`): grill-me session state CLI (all mutations go through here)
  - `--quiet/-q`
  - `--verbose/-v`
- Subcommands:
  - `new '{"topic": "..."}'` — create a session
  - `ask '{"id", "question", ["reasoning"], ["depends_on"]}' [--session <SESSION>]` — register an open decision point
    - `--session/-s` — session slug or unique substring (default: most recent)
  - `decide '{"id", "decision", ["question"], ["reasoning"], ["source"], ["depends_on"]}' [--session <SESSION>]` — resolve an open decision point (or add+decide in one shot)
    - `--session/-s` — session slug or unique substring (default: most recent)
  - `revise <decision_id> '{"decision": "...", ["depends_on"]}' [--session <SESSION>]` — amend a decision (resets its verdict)
    - `--session/-s` — session slug or unique substring (default: most recent)
  - `rm <decision_id> [--force] [--session <SESSION>]` — remove a decision point from a session
    - `--force` — bypass the referential-integrity check (dangling depends_on allowed)
    - `--session/-s` — session slug or unique substring (default: most recent)
  - `verdict <decision_id> '{"result": "VERIFIED|DISPUTED|UNVERIFIABLE", "evidence": "..."}' [--session <SESSION>]` — record a verification verdict
    - `--session/-s` — session slug or unique substring (default: most recent)
  - `plan <path> [--session <SESSION>]` — record the path of the model-authored plan artifact
    - `--session/-s` — session slug or unique substring (default: most recent)
  - `mark-pending-execution [--backlog-slug <BACKLOG_SLUG>] [--session <SESSION>]` — flag a session's plan as ready for clear-and-go resume
    - `--backlog-slug` — work_tracker.py item this plan belongs to, if any
    - `--session/-s` — session slug or unique substring (default: most recent)
  - `pending-plan [--consume]` — print (and optionally consume) the most recent pending-execution plan
    - `--consume` — clear pending_execution on the printed session (one-shot)
  - `next [--session <SESSION>]` — print the first frontier-ready open decision point
    - `--session/-s` — session slug or unique substring (default: most recent)
  - `frontier [--session <SESSION>]` — print the batch of currently-askable (dependency-resolved) open decisions
    - `--session/-s` — session slug or unique substring (default: most recent)
  - `render [--session <SESSION>]` — print session status as markdown
    - `--session/-s` — session slug or unique substring (default: most recent)
  - `list` — list sessions
  - `show [<decision_id>] [--session <SESSION>]` — print session (or one decision) as JSON
    - `decision_id` (nargs: ?)
    - `--session/-s` — session slug or unique substring (default: most recent)
- Explicit exit codes: `1`, `2`
- Failure states: `ambiguous-session`, `force-needed`, `interrupted`, `invalid`, `no-session`, `session-damaged`, `unclassified`, `usage`
- Depends on: `agent_toolkit_paths.py`, `cli_common.py`, `failure_contract.py`, `migration_lock.py`
- Exceptions:
  - `class GrillSessionError(Exception)` — Base class for every typed session-service failure.
  - `class SessionNotFoundError(GrillSessionError)` — No readable session exists for the requested slug.
  - `class SessionFileError(GrillSessionError)` — A session file exists but is corrupt, not a JSON object, or has an unrecognized schema version.
  - `class DecisionNotFoundError(GrillSessionError)` — The named decision id does not exist within the session.
  - `class CycleError(GrillSessionError)` — A ``depends_on`` change would introduce a dependency cycle.
  - `class ValidationError(GrillSessionError)` — A patch field value, state transition, or ``depends_on`` payload is invalid.
- Public classes:
  - `class Verdict(TypedDict)` — A recorded verification result for one decision.
  - `class Decision(TypedDict)` — One decision point within a grill session.
  - `class Session(TypedDict)` — A grill session as stored at ``<session store>/<slug>.json``.
  - `class DecisionPatch(TypedDict, total=False)` — Partial-update payload for the decision-mutation service functions.
  - `class GrillState(StrEnum)` — The failure states ``grill.py`` can name in its footer.
  - `class StoreScan(TypedDict)` — Result of classifying a session store's ``*.json`` entries.
- Public functions:
  - `today() -> str` — Return today's date as an ISO-8601 string (``YYYY-MM-DD``).
  - `now() -> str` — Return the current local time as a full ISO-8601 timestamp.
  - `die(context: str, msg: str, *, state: GrillState | failure_contract.SharedState = GrillState.INVALID) -> NoReturn` — Print an error to stderr and raise FailureExit carrying its state.
  - `slugify(text: str) -> str` — Lowercase ``text`` and collapse runs of non-alphanumerics to single hyphens.
  - `validate_decision_id(decision_id: str, context: str) -> None` — Validate a decision id's format and length (CLI contract: exits).
  - `parse_json_arg(raw: str, context: str) -> dict[str, object]` — Parse a CLI argument as a JSON object.
  - `session_path(slug: str, data_dir: Path | None = None) -> Path` — Return the on-disk path for the session identified by ``slug``.
  - `open_session(slug: str, *, data_dir: Path | None = None) -> Session` — Load one session by exact slug as a typed service operation.
  - `load_session(slug: str) -> Session` — Load one session by slug, rendering service errors for the CLI.
  - `ensure_data_dir(data_dir: Path | None = None) -> None` — Create the grill data directory if it is missing.
  - `save_session(session: Session, data_dir: Path | None = None) -> None` — Atomically persist ``session`` to its slug-derived path.
  - `scan_sessions(*, data_dir: Path | None = None) -> StoreScan` — Classify every ``*.json`` entry in the session store by name and shape.
  - `warn_store_scan(scan: StoreScan, *, script: str = 'grill') -> None` — Print one redacted stderr diagnostic per entry :func:`scan_sessions` excluded.
  - `all_session_slugs(data_dir: Path | None = None) -> list[str]` — Return every session-candidate slug on disk, sorted, or ``[]`` if none.
  - `all_sessions(*, data_dir: Path | None = None) -> list[Session]` — Bulk-load every readable session, sorted by file name.
  - `session_lock(slug: str, *, data_dir: Path | None = None) -> Iterator[None]` — Hold an exclusive lock over one session's read-modify-write cycle.
  - `resolve_session(arg: str | None, context: str) -> Session` — Resolve ``--session`` (see :func:`_resolve_slug`) and load it.
  - `find_decision(session: Session, decision_id: str, context: str) -> Decision` — Find a decision by id within a session (CLI contract: exits on miss).
  - `is_open(decision: Decision) -> bool` — Return whether ``decision`` has not yet been decided.
  - `confirm(context: str, slug: str, detail: str, verbose: bool = False) -> None` — Echo a mutating command's outcome to stderr.
  - `touch(session: Session) -> None` — Stamp ``session['updated']`` with the current timestamp, in place.
  - `frontier(session: Session) -> DecisionList` — Return every open decision whose dependencies are all resolved.
  - `ask_decision(slug: str, decision_id: str, patch: DecisionPatch, *, data_dir: Path | None = None) -> Decision` — Register a new open decision point in the session.
  - `record_decision(slug: str, decision_id: str, patch: DecisionPatch, *, data_dir: Path | None = None) -> Decision` — Resolve an open decision point, or add-and-decide in one shot.
  - `revise_decision(slug: str, decision_id: str, patch: DecisionPatch, *, data_dir: Path | None = None) -> Decision` — Amend a decided decision's text, resetting its verdict.
  - `record_verdict(slug: str, decision_id: str, verdict: Verdict, *, data_dir: Path | None = None) -> Decision` — Record a verification result for a decided decision.
  - `frontier_of(session: Session) -> DecisionList` — Service-API name for :func:`frontier` — every open decision whose dependencies are all resolved.
  - `render_markdown(session: Session) -> str` — Render a session's status as a Markdown document.
- Subcommand handlers: `cmd_new`, `cmd_ask`, `cmd_decide`, `cmd_revise`, `cmd_rm`, `cmd_verdict`, `cmd_plan`, `cmd_mark_pending_execution`, `cmd_pending_plan`, `cmd_next`, `cmd_frontier`, `cmd_render`, `cmd_list`, `cmd_show`
- Tested by: `test/test_adversarial_review.py`, `test/test_grill.py`, `test/test_grill_footer.py`, `test/test_migration_lock_adoption.py`, `test/test_to_tickets_runner.py`

### `agent-scripts/guard_rails.py`

Pre-tool guard shared by every harness: refuse a write into a repository's main checkout while a backlog item for that repository is in progress (except a write under a repo-declared, gitignored provenance root -- see ``.guard-rails.json`` and the module's ``_declared_provenance_roots``), warn when the current worktree's base has fallen behind ``origin/main`` (or ``origin/<integration_branch>`` for an item that declares one), (Bash, Claude Code, agy and Copilot) deny the git-native ways to defeat the no-commit-on-main git hook (``githooks/pre-commit`` / ``githooks-global/pre-commit``), and require an active backlog-item claim before a write that points at an in-progress item. It also denies a write into the question-answers data directory and a Bash command naming that data path -- a deterrent against a worker forging the foreman's answer, not a security boundary (any command line naming the path is refused, including other commands' arguments).

- Installed at: `~/.agent-toolkit/scripts/guard_rails.py` (all harnesses)
- Entrypoint: not executable, `#!/usr/bin/env python3`
- CLI (`argparse`): pre-tool guard shared by every harness
  - `--harness` — name the calling harness: claude/agy/copilot read that harness's payload on stdin and answer in its shape; pi and opencode use the neutral flag form and only label the audit trail (choices: claude, agy, copilot, pi, opencode)
  - `--tool` — tool name, for the neutral form
  - `--cwd` — session working directory, for the neutral form
  - `--path` — target file path, for the neutral write-family form
  - `--command` — shell command, for the neutral bash-family form
  - `--quiet/-q`
  - `--verbose/-v`
- Environment: `GUARD_RAILS_LIVE_REPO`, `GUARD_RAILS_NO_FAST_PATH`, `GUARD_RAILS_OFF`
- Explicit exit codes: `0`
- Depends on: `agent_toolkit_paths.py`, `backlog_claim_lookup.py`, `cli_common.py`, `migration_lock.py`, `work_tracker_impl.py`, `work_tracker_storage.py`, `worker_policy.py`, `worktree_provenance.py`
- Public classes:
  - `class Request` — A normalized tool call: what family, from where, against which path (write-family) or command (bash-family).
  - `class Verdict`
  - `class RepoInfo`
- Public functions:
  - `tool_family(name: object) -> str` — Collapse a harness's tool name to a family.
  - `bash_trigger_free(command: str) -> bool` — Whether ``command`` provably cannot trip any bash-family deny rule.
  - `common_dir_of(directory: str) -> str | None` — Canonical git common directory for a path, or None if it is not in a repo.
  - `repo_info(directory: str) -> RepoInfo | None` — Classify a directory: which repo, worktree or main checkout, bare or not, and on which branch.
  - `live_install_repo(home: Path | None = None) -> Path | None` — Return the repository root of the live install source, or None if unknown.
  - `is_live_install_source(info: RepoInfo) -> bool` — Whether this repository is the live install source where harness scripts are symlinked from.
  - `evaluate_bash_override(command: str, cwd: str) -> Verdict` — Deny the git-native ways to defeat the no-commit-on-main git hook, on a protected branch only -- see the module docstring.
  - `evaluate_bash_destructive(command: str) -> Verdict` — Deny ``sudo`` and ``rm -rf`` for agy's and Copilot's shell tools, mirroring pi's guard-rails.ts, and the operator-only foreman authority grant/revoke.
  - `evaluate(req: Request, claims: BacklogClaimLookup) -> Verdict` — Dispatch a normalized call: Bash calls to the hook-defeat check, write-family calls to :func:`_evaluate_write` once per target path.
  - `parse_payload(harness: str, payload: object) -> Request | None` — Normalize a harness's native hook payload.
  - `render(harness: str | None, verdict: Verdict) -> tuple[str, int]` — Shape a verdict into the harness's own reply.
  - `build_parser() -> argparse.ArgumentParser`
  - `run(argv: list[str] | None = None) -> int` — :func:`main`, failing closed in a worker session: an error or the worker deadline denies the call there.
- Tested by: `test/test_guard_rails.py`, `test/test_guard_rails_agy_bash.py`, `test/test_guard_rails_claim.py`, `test/test_guard_rails_copilot_apply_patch.py`, `test/test_guard_rails_copilot_bash.py`, `test/test_guard_rails_fast_path.py`, `test/test_guard_rails_git_layer.py`, `test/test_guard_rails_provenance.py`, `test/test_guard_rails_question_answers.py`, `test/test_guard_rails_stale_base.py`, `test/test_guard_rails_topology.py`, `test/test_migration_lock_adoption.py`, `test/test_slug_check_hook.py`, `test/test_worker_policy.py`

### `agent-scripts/guard_rails_report.py`

guard_rails_report.py — read-only report over the guard-rails audit log.

- Installed at: `~/.agent-toolkit/scripts/guard_rails_report.py` (all harnesses)
- Entrypoint: not executable, `#!/usr/bin/env python3`
- CLI (`argparse`): read-only report over the guard-rails audit log
  - `--json/-j` — emit JSON
  - `--limit` — rows per text section (default: 10)
  - `--threshold` — candidate denials (default: 3)
  - `--max-lines` — newest N lines (default: 50000)
  - `--quiet/-q`
  - `--verbose/-v`
- Depends on: `agent_toolkit_paths.py`, `cli_common.py`
- Public functions:
  - `build_report(path: Path, *, threshold: int, max_lines: int) -> dict[str, object]` — Aggregate the audit log's newest ``max_lines`` lines into one report.
  - `render_text(report: dict[str, object], *, limit: int, threshold: int) -> str` — Render ``report`` as the human-readable text form.
  - `build_parser() -> argparse.ArgumentParser`
- Tested by: `test/test_guard_rails_report.py`

### `agent-scripts/guidance_audit.py`

guidance_audit.py — audit-by-inspection for hand-authored, agent-facing docs.

- Installed at: `~/.agent-toolkit/scripts/guidance_audit.py` (all harnesses)
- Entrypoint: not executable, `#!/usr/bin/env python3`
- CLI (`argparse`): Audit hand-authored, agent-facing docs for mechanically-checkable stale references and per-section human-review staleness.
  - `--quiet/-q`
  - `--verbose/-v`
- Subcommands:
  - `check [--repo-root <REPO_ROOT>] [--doc-set <DOC_SET>] [--agent-toolkit-root <AGENT_TOOLKIT_ROOT>]` — scan the configured doc-set and print a findings + staleness report (default)
    - `--repo-root` — repo root to scan (default: this checkout)
    - `--doc-set` — which built-in doc-set config to use. No default -- either pass this, or let <repo-root>/guidance-audit.toml be auto-discovered (never both). (choices computed at runtime)
    - `--agent-toolkit-root` — agent-toolkit checkout used to resolve cross-repo script citations for doc-sets with cross_repo_scripts set (default: this script's own checkout, else $AGENT_TOOLKIT_PATH, else ~/Workspace/agent-toolkit/agent-toolkit, else ~/Workspace/agent-toolkit)
  - `mark-reviewed [--repo-root <REPO_ROOT>] [--doc-set <DOC_SET>] [--agent-toolkit-root <AGENT_TOOLKIT_ROOT>] <doc> <heading> [--commit <COMMIT>] [--date <DATE>]` — record human sign-off that one doc's `## <heading>` section is current
    - `--repo-root` — repo root to scan (default: this checkout)
    - `--doc-set` — which built-in doc-set config to use. No default -- either pass this, or let <repo-root>/guidance-audit.toml be auto-discovered (never both). (choices computed at runtime)
    - `--agent-toolkit-root` — agent-toolkit checkout used to resolve cross-repo script citations for doc-sets with cross_repo_scripts set (default: this script's own checkout, else $AGENT_TOOLKIT_PATH, else ~/Workspace/agent-toolkit/agent-toolkit, else ~/Workspace/agent-toolkit)
    - `doc` — repo-relative doc path, e.g. AGENTS.md
    - `heading` — exact `## <heading>` text
    - `--commit` — commit sha to record (default: current HEAD)
    - `--date` — YYYY-MM-DD to record (default: today)
  - `scaffold [--repo-root <REPO_ROOT>] [--doc-set <DOC_SET>] [--agent-toolkit-root <AGENT_TOOLKIT_ROOT>] <directory> [--force]` — scaffold a rubric-compliant AGENTS.md and paired CLAUDE.md symlink in a directory
    - `--repo-root` — repo root to scan (default: this checkout)
    - `--doc-set` — which built-in doc-set config to use. No default -- either pass this, or let <repo-root>/guidance-audit.toml be auto-discovered (never both). (choices computed at runtime)
    - `--agent-toolkit-root` — agent-toolkit checkout used to resolve cross-repo script citations for doc-sets with cross_repo_scripts set (default: this script's own checkout, else $AGENT_TOOLKIT_PATH, else ~/Workspace/agent-toolkit/agent-toolkit, else ~/Workspace/agent-toolkit)
    - `directory` — repo-relative directory path to scaffold
    - `--force/-f` — overwrite existing AGENTS.md or CLAUDE.md
- Filesystem constants:
  - `DEFAULT_REPO_ROOT = Path(__file__).resolve().parents[1]`
- Explicit exit codes: `2`
- Failure states: `bad-config`, `checkout-not-found`, `interrupted`, `invalid-input`, `no-doc-set`, `scaffold-conflict`, `unclassified`, `usage`
- Depends on: `cli_common.py`, `failure_contract.py`, `gen_interfaces.py`, `link_inspect.py`, `toolkit_checkout.py`
- Exceptions:
  - `class ConfigError(Exception)` — A guidance-audit.toml, --doc-set, or links.toml resolution problem.
- Public classes:
  - `class AuditState(StrEnum)` — Failure states for guidance_audit's CLI boundary.
  - `class DocSetConfig` — What to scan for one repo: fixed docs (plus built-in discovery globs), and where its scripts live.
  - `class UndocumentedDir`
  - `class Section` — One `##` heading's line range.
  - `class Claim`
  - `class Finding`
  - `class SectionStatus`
  - `class CheckResult`
- Public functions:
  - `load_external_doc_set(repo_root: Path) -> DocSetConfig | None` — Load `<repo_root>/guidance-audit.toml` into a `DocSetConfig`, or `None` if the file doesn't exist.
  - `resolve_doc_set(repo_root: Path, doc_set_name: str | None) -> tuple[DocSetConfig, str]` — Resolve the doc-set to use for `repo_root`, given the (possibly absent) `--doc-set` value.
  - `discover_agents_md(repo_root: Path) -> list[str]` — Return every tracked `AGENTS.md`'s repo-relative path, sorted.
  - `discover_undocumented_dirs(repo_root: Path, threshold: int = UNDOCUMENTED_DIR_THRESHOLD) -> list[UndocumentedDir]` — Flag a top-level directory that looks complex enough to warrant its own `AGENTS.md` but doesn't have one -- the inverse signal from the rest of this module: not "this existing doc is stale" but "no one has written a doc for this yet." Purely a suggestion for a human to weigh; never creates anything.
  - `discover_basename_index(repo_root: Path, agent_toolkit_root: Path | None = None) -> dict[str, list[str]]` — Map every tracked file's basename to its repo-relative path(s).
  - `discovered_docs(repo_root: Path, doc_set: DocSetConfig) -> list[str]` — Union of the doc-set's fixed docs (only those present), its `doc_globs` matches, and every auto-discovered `AGENTS.md` -- a fixed doc absent from this repo (e.g.
  - `discover_scripts(repo_root: Path, doc_set: DocSetConfig, agent_toolkit_root: Path | None = None) -> dict[str, Path]` — Map every script basename under the doc-set's script directories (plus its root entrypoints) to its path -- the universe of scripts a command citation can legitimately name.
  - `classify_span(text: str, known_scripts: set[str]) -> tuple[str, str, list[str], str | None, str | None] | None` — Classify one code-span's text as a path or command claim, or None if it isn't claim-shaped at all (a bare flag, an env var name, a glob pattern, a generic shell command with no known script in it, ...).
  - `parse_document(doc_relpath: str, text: str, known_scripts: set[str]) -> tuple[list[Section], list[Claim]]` — One pass over a doc's lines: track `##` headings and fenced-code state together, so a `## `-looking line inside a fenced example is never mistaken for a real section boundary.
  - `check_path_claim(claim: Claim, repo_root: Path, basename_index: dict[str, list[str]], agent_toolkit_root: Path | None = None) -> str | None` — Verify a path claim's file/dir exists, and -- when it carries a `#fragment` -- that a matching `##` heading exists in the target doc.
  - `check_command_claim(claim: Claim, scripts: dict[str, Path], cli_cache: dict[Path, gen_interfaces.CliSpec | None], repo_root: Path, basename_index: dict[str, list[str]]) -> str | None` — Verify a command claim's script exists and its cited flags/subcommands are real, by reusing `gen_interfaces`'s own argparse extraction and invocation validator -- the same machinery it uses to keep INTERFACES.md honest, rather than a second implementation of argparse introspection.
  - `git_blame_range(repo_root: Path, doc: str, start_line: int, end_line: int) -> tuple[str | None, str | None]` — Last commit (short sha, date) that touched a section's line range, via `git log -L` -- the secondary staleness signal for a section with no review-state entry yet.
  - `load_state(repo_root: Path, doc_set: DocSetConfig) -> dict[str, dict[str, str]]`
  - `run_check(repo_root: Path, doc_set_name: str | None, agent_toolkit_root: Path | None = None) -> CheckResult` — Check the doc-set's claims and section review ages.
  - `render_report(result: CheckResult, doc_set_label: str) -> str`
  - `mark_reviewed(repo_root: Path, doc_set: DocSetConfig, doc: str, heading: str, result: CheckResult, *, commit: str | None = None, date: str | None = None, reviewed_by: str = 'human-confirmed') -> None` — Record human sign-off that one doc's ``## <heading>`` section is current — the sole supported state-writer in this module.
  - `build_parser() -> argparse.ArgumentParser`
- Subcommand handlers: `cmd_check`, `cmd_mark_reviewed`, `cmd_scaffold`
- Tested by: `test/test_failure_contract.py`, `test/test_guidance_audit.py`

### `agent-scripts/harness_discovery_check.py`

SessionStart hook + CLI: detect when a harness's instruction-file discovery behavior changes, without pinning harness versions in the repo.

- Installed at: `~/.agent-toolkit/scripts/harness_discovery_check.py` (all harnesses)
- Entrypoint: not executable, `#!/usr/bin/env python3`
- CLI (`argparse`): Detect harness instruction-file discovery changes by probing each installed harness once per binary.
  - `--quiet/-q`
  - `--verbose/-v`
- Subcommands:
  - `check [--hook] [--strict]` — compare installed harnesses against this machine's probe records (default)
    - `--hook` — SessionStart mode: launch background probes, print only problems, exit 0
    - `--strict` — exit 2 when an installed harness has no current HOLD record
  - `probe [--harness {claude,opencode,pi,copilot,agy,codex}] [--record] [--expect-identity <EXPECT_IDENTITY>] [--lock-fd <LOCK_FD>]` — live semantic verification (~10-15 cheap API calls)
    - `--harness` — probe a single harness instead of all supported ones (choices: claude, opencode, pi, copilot, agy, codex)
    - `--record` — confirm any mismatch and write each verdict to this machine's record
    - `--expect-identity` — (used by check --hook) path:mtime_ns:size the probe was launched for
    - `--lock-fd` — (used by check --hook) inherited descriptor holding the probe lock
- Environment: `CODEX_PROBE_MODEL`, `OPENCODE_PROBE_MODEL`
- Depends on: `cli_common.py`, `harness_spec.py`
- Exceptions:
  - `class HarnessCheckError(Exception)` — Raised when a harness check can't proceed (subprocess failure, not a missing binary).
- Public functions:
  - `resolve_binary(name: str) -> Path | None` — Resolve a harness binary via ``shutil.which`` then ``Path.resolve()``.
  - `run_version(name: str, binary: Path, run_command: Callable[..., subprocess.CompletedProcess[str]] | None = None) -> str` — Run ``<binary> --version`` and return the extracted version string.
  - `probe_schema() -> str` — Hash of everything a recorded verdict depends on besides the binary: each harness's expected tokens, the fixture's token labels and layout, and :data:`PROBE_LOGIC_VERSION`.
  - `read_record(name: str) -> dict[str, object] | None` — The record for ``name``, or ``None`` when absent, unreadable or not a JSON object (a corrupt record is treated as missing and re-probed).
  - `write_record(name: str, record: dict[str, object]) -> bool` — Atomically replace ``name``'s record (temp file + rename).
  - `build_parser() -> argparse.ArgumentParser`
- Subcommand handlers: `cmd_check`, `cmd_probe`
- Tested by: `test/test_harness_discovery_check.py`, `test/test_harness_spec.py`

### `agent-scripts/harness_spec.py`

Declarative harness specification registry.

- Installed at: `~/.agent-toolkit/scripts/harness_spec.py` (all harnesses)
- Entrypoint: not executable, `#!/usr/bin/env python3`
- CLI: none (library module).
- Filesystem constants:
  - `LIFECYCLE_HOOKS = {'PreToolUse': {'claude': {'type': 'command', 'matcher': 'Write|Edit|MultiEdit|NotebookEdit|Bash', 'command': 'python3 ~/.agent-toolkit/scripts/guard_rails.py --harness claude'}, 'copilot': {'type': 'command', 'matcher': 'create|edit|apply_patch|bash|view|rg|grep', 'bash': 'python3 ~/.agent-toolkit/scripts/guard_rails.py --harness copilot', 'timeoutSec': 10}, 'agy': {'block': 'worktree-guard', 'matcher': 'write_to_file|replace_file_content|run_command|view_file', 'command': 'python3 ~/.agent-toolkit/scripts/guard_rails.py --harness agy', 'timeout': 10, 'type': 'command'}}, 'PostToolUse': {'claude': {'type': 'command', 'matcher': 'Write|Edit', 'command': 'jq -r \'.tool_response.filePath // .tool_input.file_path // empty\' | { read -r f; [ -n "$f" ] || exit 0; case "$f" in *.py) ;; *) exit 0 ;; esac; d=$(dirname "$f"); while [ "$d" != "/" ] && [ ! -f "$d/pyproject.toml" ]; do d=$(dirname "$d"); done; [ -f "$d/pyproject.toml" ] || exit 0; ( cd "$d" && uv run ruff check --fix "$f" >/dev/null 2>&1; uv run ruff format "$f" >/dev/null 2>&1 ); } || true'}, 'copilot': {'type': 'command', 'matcher': 'create|edit', 'bash': 'jq -r \'.toolArgs | fromjson | .path // empty\' | { read -r f; [ -n "$f" ] || exit 0; case "$f" in *.py) ;; *) exit 0 ;; esac; d=$(dirname "$f"); while [ "$d" != "/" ] && [ ! -f "$d/pyproject.toml" ]; do d=$(dirname "$d"); done; [ -f "$d/pyproject.toml" ] || exit 0; ( cd "$d" && uv run ruff format "$f" >/dev/null 2>&1 && uv run ruff check --fix "$f" >/dev/null 2>&1 ); } || true', 'timeoutSec': 15}, 'agy': {'block': 'ruff-format-on-edit', 'matcher': 'write_to_file|replace_file_content', 'command': 'f=$(jq -r \'.toolCall.args.TargetFile // empty\'); case "$f" in *.py) d=$(dirname "$f"); while [ "$d" != "/" ] && [ ! -f "$d/pyproject.toml" ]; do d=$(dirname "$d"); done; if [ -f "$d/pyproject.toml" ]; then ( cd "$d" && uv run ruff format "$f" >/dev/null 2>&1 && uv run ruff check --fix "$f" >/dev/null 2>&1 ); fi ;; esac; echo \'{}\'', 'timeout': 15, 'type': 'command'}}, 'SessionStart': {'claude': [{'hooks': [{'type': 'command', 'command': "if [ -e ~/.agent-toolkit/scripts/sessionstart_checks.py ]; then python3 ~/.agent-toolkit/scripts/sessionstart_checks.py; else echo 'agent-toolkit session-start hook missing, run install.py --check-links'; fi", 'timeout': 45}]}], 'claude-work': [{'hooks': [{'type': 'command', 'command': "python3 ~/.agent-toolkit/scripts/work_tracker.py render 2>&1 || echo '[work_tracker] render failed — run /dashboard to debug'"}, {'type': 'command', 'command': 'python3 ~/.agent-toolkit/scripts/grill.py pending-plan --consume'}, {'type': 'command', 'command': 'python3 ~/.agent-toolkit/scripts/bundle_drift_check.py 2>/dev/null'}, {'type': 'command', 'command': 'python3 ~/.agent-toolkit/scripts/settings_seed_drift_check.py check --hook 2>/dev/null'}]}], 'copilot': {'type': 'command', 'bash': "if [ -e ~/.agent-toolkit/scripts/sessionstart_checks.py ]; then python3 ~/.agent-toolkit/scripts/sessionstart_checks.py; else echo 'agent-toolkit session-start hook missing, run install.py --check-links'; fi", 'timeoutSec': 45}}, 'UserPromptSubmit': {'claude': {'type': 'command', 'command': 'python3 ~/.agent-toolkit/scripts/stale_cache_check.py', 'timeout': 10}}, 'Notification': {'claude': {'type': 'command', 'matcher': 'idle_prompt|permission_prompt', 'command': "python3 ~/.agent-toolkit/scripts/notify.py --harness 'Claude' --title 'Claude Code' --message 'Waiting for input' --type waiting_for_input"}}, 'Stop': {'claude': [{'type': 'command', 'command': "python3 ~/.agent-toolkit/scripts/notify.py --harness 'Claude' --title 'Claude Code' --message 'Task completed' --type completed"}, {'type': 'command', 'command': 'python3 ~/.agent-toolkit/scripts/foreman_watch_check.py'}], 'copilot': [{'type': 'command', 'bash': "python3 ~/.agent-toolkit/scripts/notify.py --harness 'Copilot' --title 'Copilot CLI' --message 'Agent finished' --type completed", 'timeoutSec': 10}, {'type': 'command', 'bash': 'python3 ~/.agent-toolkit/scripts/foreman_watch_check.py', 'timeoutSec': 10}], 'agy': {'block': 'notify-on-stop', 'command': "python3 ~/.agent-toolkit/scripts/notify.py --harness 'AGY' --title 'Antigravity' --message 'Run completed' --type completed >/dev/null 2>&1; echo '{}'", 'timeout': 10, 'type': 'command'}}}`
- Exceptions:
  - `class VersionPinError(ValueError)` — A harness's version pin could not be read from its manifest.
- Public classes:
  - `class FeatureSupportState(StrEnum)` — Lifecycle support states for a required feature declaration.
  - `class FeatureImplementation` — Declaration of a harness's implementation of a required feature.
  - `class HarnessSpec` — Specification and discovery facts for a single AI agent harness.
- Public functions:
  - `apply_toolkit_path_tokens(text: str) -> str` — Replace every `{{TOOLKIT_SCRIPTS}}` / `{{TOOLKIT_DATA}}` in ``text``.
  - `spec(name: str) -> HarnessSpec` — Return the HarnessSpec for the given harness name.
  - `read_manifest_pin(package_json: Path, package: str) -> str` — Return the exact ``devDependencies[package]`` version in ``package_json``.
  - `binary(name: str) -> str` — Return the CLI binary name for the given harness.
  - `install_hint(name: str) -> str` — Return the installation hint for the given harness.
  - `fallback_paths(name: str) -> tuple[str, ...]` — Return the fallback probe paths for the given harness.
  - `expected_filenames(name: str) -> frozenset[str]` — Return the expected instruction filenames loaded by the given harness.
  - `probe_expected_root(name: str) -> frozenset[str]` — Return the fixture root tokens expected for the given harness.
  - `feature_spec(harness: str, feature: str) -> FeatureImplementation` — Return the FeatureImplementation declaration for a harness and feature.
  - `assert_feature_coverage(repo_root: Path | None = None) -> None` — Validate that all active harnesses have declared valid implementations for all required features.
- Tested by: `test/test_agent_toolkit_paths.py`, `test/test_check_toolkit_paths.py`, `test/test_gen_hooks.py`, `test/test_gen_keybinds.py`, `test/test_harness_discovery_check.py`, `test/test_harness_feature_coverage.py`, `test/test_harness_spec.py`, `test/test_herdr_hook_ownership.py`, `test/test_install.py`, `test/test_permission_matrix.py`, `test/test_sessionstart_checks.py`, `test/test_settings_seed_drift_check.py`, `test/test_setup_check.py`

### `agent-scripts/herdr_queue_runner.py`

Launch supported agents in herdr tabs to work backlog items; a worker launch prints a `commit_approval` field with that harness's commit-gate transport.

- Installed at: `~/.agent-toolkit/scripts/herdr_queue_runner.py` (all harnesses)
- Entrypoint: not executable, `#!/usr/bin/env python3`
- CLI (`argparse`): Launch supported agents in herdr tabs to work backlog items; a worker launch prints a `commit_approval` field with that harness's commit-gate transport.
- Subcommands:
  - `launch --slug <SLUG> [--run <RUN>] [--model <MODEL>] [--reasoning-effort <REASONING_EFFORT>] [--cwd <CWD>] [--kind <KIND>] [--handoff] [--launch-budget N]` — start a worker on one backlog item
    - `--slug` — the backlog item the worker runs (required)
    - `--run` — record the launched item as a member of this foreman run
    - `--model` — pinned model; pi/agy/copilot are preflighted against their catalogues before launch
    - `--reasoning-effort` — Copilot reasoning effort (default: high) (choices computed at runtime)
    - `--cwd` — working directory for pi (--slug launches default to the item's repository main checkout; agy, codex and copilot resolve the item's worktree instead)
    - `--kind` — agent harness (default: the backlog config's default_worker_kind, else pi; its default_worker_model applies only to that kind) (choices computed at runtime)
    - `--handoff` — worker stops after its commit gate and prints the FOREMAN-HANDOFF line, leaving the landing to the foreman (--slug --kind pi|copilot|agy only)
    - `--launch-budget` — number of repo-counted launch commands the worker may run before each further one needs a foreman approval (class launch); per item, survives relaunch
  - `watch <agents> [--prefix <PREFIX>] [--state <STATE>] [--run <RUN>] [--ack NAME=SEQ] [--ack-gone NAME] [--ack-error TOKEN] [--grace-s <GRACE_S>] --timeout-s <TIMEOUT_S> [--poll-s <POLL_S>] [--strict] [--cost-cap-agent USD] [--cost-cap-total USD] [--cost-cap-watched USD] [--aic-cap-agent AIC] [--aic-cap-watched AIC] [--aic-cost-step AIC] [--cost-step USD] [--cost-remind-s N] [--call-cap-agent CALLS] [--call-cap-total CALLS] [--elapsed-cap-agent SECONDS] [--elapsed-cap-total SECONDS] [--planning-note-usd USD] [--compact] [--ack-cost TOKEN]` — report the first of N agents that needs attention
    - `agents` — agent names to watch (nargs: +)
    - `--prefix` — also watch agents whose name has this slug-head prefix
    - `--state` — watch state file
    - `--run` — the run whose fixed watch-state file to use
    - `--ack` — acknowledge NAME at SEQ before polling (repeatable)
    - `--ack-gone` — acknowledge a gone agent before polling (repeatable)
    - `--ack-error` — acknowledge a reported Copilot turn failure or worker guard error before polling (repeatable; pass the report's error ack token verbatim)
    - `--grace-s` — suppress idle reports for this long after first sight (default 60)
    - `--timeout-s` — exit 124 after this long with nothing to report (required)
    - `--poll-s` — seconds between polls (default 15)
    - `--strict` — reject positional names absent from the first listing
    - `--cost-cap-agent` — alert when a watched pi agent's session cost reaches USD (pi's price-table estimate, not provider billing)
    - `--cost-cap-total` — alert when every pi session's cost since local midnight reaches USD
    - `--cost-cap-watched` — alert when the summed pi session cost of the watched agents reaches USD (pi's price-table estimate; pi sessions only, never summed across harnesses)
    - `--aic-cap-agent` — alert when a watched Copilot agent's session spend reaches AIC
    - `--aic-cap-watched` — alert when the summed watched Copilot session spend reaches AIC
    - `--aic-cost-step` — an acked AIC over-cap alert re-fires after this much more AIC (default: 1.0)
    - `--cost-step` — an acked cost alert re-fires after this much more spend (default 1.0)
    - `--cost-remind-s` — an acked alert whose spend is not observable (unmeasured, incomplete, overflow) re-fires after N seconds (default 900)
    - `--call-cap-agent` — alert when a watched agy agent's recorded-session call count reaches CALLS (child agy sessions are not counted)
    - `--call-cap-total` — alert when the aggregate recorded-session calls across watched agy agents reaches CALLS (child agy sessions are not counted)
    - `--elapsed-cap-agent` — elapsed-time cap (seconds) fallback for a watched agy agent with an unreadable database
    - `--elapsed-cap-total` — aggregate elapsed-time cap (seconds) fallback for watched agy agents with unreadable databases
    - `--planning-note-usd` — report a one-line planning note for a watched pi worker whose session spend reaches USD with no file written yet (report-only, acked via --ack-cost)
    - `--compact` — print one-line reports without per-agent session paths
    - `--ack-cost` — acknowledge a cost/call/elapsed/planning alert by the 'ack' token its report printed (repeatable; needs the cap or flag that produced it)
  - `answer <agent> --expect-pane <EXPECT_PANE> [--option <OPTION>] [--index <INDEX>] [--other] [--text <TEXT>] [--settle-s <SETTLE_S>] [--channel-timeout-s <CHANNEL_TIMEOUT_S>]` — answer a pi question call or a Copilot ask_user call by option, index or --other; an unmatched --option or out-of-range --index lists the option labels
    - `agent` — the worker's herdr agent name
    - `--expect-pane` — the pane this worker is parked in (required)
    - `--option` — match a listed option label; for Copilot, an exact schema label or value
    - `--index` — select by 1-based option index
    - `--other` — select the free-text escape option
    - `--text` — free-text to send (only with --other)
    - `--settle-s` — seconds per wait for a cancellation, the worker's status, or the pi tool result once the answer is taken (default 5) (default: 5.0)
    - `--channel-timeout-s` — seconds to wait for pi's question tool to take the answer before falling back to esc-then-prompt (default 10)
  - `grant <agent> --expect-pane <EXPECT_PANE> --class <CLASS> [--worktree <WORKTREE>] [--frozen-reviewed]` — grant a marked worker one approval-tier action (commit, dependency, outside-write, frozen-edit or launch); exit 3 on wrong-worker, record-unreadable or frozen-files
    - `agent` — the worker's herdr agent name
    - `--expect-pane` — the pane this worker is parked in (required)
    - `--class` — the approval-tier action to allow once (choices computed at runtime; required)
    - `--worktree` — for --class commit, the real path of the worktree the foreman reviewed; required, and refused if left as the run-status placeholder
    - `--frozen-reviewed` — for --class commit, acknowledge staged edits to declared frozen files after review; a malformed declaration is still refused
  - `approve <agent> --expect-pane <EXPECT_PANE> --class <CLASS> [--worktree <WORKTREE>] [--frozen-reviewed] [--option <OPTION>] [--index <INDEX>] [--other] [--text <TEXT>] [--settle-s <SETTLE_S>] [--channel-timeout-s <CHANNEL_TIMEOUT_S>]` — grant a worker an approval class, then answer its open question
    - `agent` — the worker's herdr agent name
    - `--expect-pane` — the pane this worker is parked in (required)
    - `--class` — the approval-tier action to allow once (choices computed at runtime; required)
    - `--worktree` — for --class commit, the real path of the worktree the foreman reviewed; required, and refused if left as the run-status placeholder
    - `--frozen-reviewed` — for --class commit, acknowledge staged edits to declared frozen files after review; a malformed declaration is still refused
    - `--option` — match a listed option label; for Copilot, an exact schema label or value
    - `--index` — select by 1-based option index
    - `--other` — select the free-text escape option
    - `--text` — free-text to send (only with --other)
    - `--settle-s` — seconds per wait for a cancellation, the worker's status, or the pi tool result once the answer is taken (default 5) (default: 5.0)
    - `--channel-timeout-s` — seconds to wait for pi's question tool to take the answer before falling back to esc-then-prompt (default 10)
  - `handoff <agent> --expect-pane <EXPECT_PANE>` — print a worker's last FOREMAN-HANDOFF line from the record of the harness it ran as (pi session, copilot events.jsonl, agy transcript), else its pane; exit 3 on no-line, stale-line (commit is not the worktree HEAD) or wrong-worker; exit 2 when the agy transcript cannot be read or a pi session log has a malformed line
    - `agent` — the worker's herdr agent name
    - `--expect-pane` — the pane this worker runs in (required)
  - `gate <agent> --expect-pane <EXPECT_PANE>` — print a worker's open question, its options and the report before it from its session record
    - `agent` — the worker's herdr agent name
    - `--expect-pane` — the pane this worker is parked in (required)
  - `close <agent> --expect-pane <EXPECT_PANE> [--force]` — close a finished worker's tab (its item closed: done or obe; the agent idle or done)
    - `agent` — the worker's herdr agent name
    - `--expect-pane` — the pane this worker runs in (required)
    - `--force` — operator override: skip the item-done and agent-status checks (never the pane, tab or exclusivity checks)
  - `probe --kind {pi,copilot,agy,codex} [--model <MODEL>] [--cwd <CWD>]` — verify agent readiness and prompt receipt in a scratch tab
    - `--kind` — agent harness to probe (choices: pi, copilot, agy, codex; required)
    - `--model` — model passed through to harness after a bare --
    - `--cwd` — scratch tab working directory
  - `run-status --run <RUN>` — print a run's live state as JSON only
    - `--run` (required)
  - `run-add <run> <slug>` — record items as members of a run
    - `slug` (nargs: +)
  - `run-remove <run> <slug>` — remove items from a run
    - `slug` (nargs: +)
- Environment: `COPILOT_AGENT_SESSION_ID`, `GIT_CONFIG_GLOBAL`, `GIT_DIR`, `GIT_WORK_TREE`, `PATH`, `XDG_CONFIG_HOME`
- Filesystem constants:
  - `WORK_TRACKER = Path(__file__).parent / 'work_tracker.py'`
  - `AGY_CONFIG_DIR = Path.home() / '.gemini' / 'antigravity-cli'`
- Explicit exit codes: `1`, `2`
- Failure states: `herdr-drift`, `herdr-refused`, `interrupted`, `invalid`, `item-state`, `live-tab`, `precondition`, `probe-failed`, `prompt-unconfirmed`, `store-unreadable`, `unclassified`, `usage`, `watch-locked`, `watch-refused`, `wrong-target`
- Depends on: `agent_toolkit_paths.py`, `agy_workspace_trust.py`, `analyze_sessions.py`, `ci_status.py`, `cli_common.py`, `failure_contract.py`, `foreman_authority.py`, `foreman_queue.py`, `guard_rails.py`, `llm_backends.py`, `migration_lock.py`, `work_tracker_impl.py`, `work_tracker_storage.py`, `work_tracker_types.py`, `worker_policy.py`, `worker_run_metrics.py`, `worktree.py`, `worktree_provenance.py`
- Exceptions:
  - `class RefusedError(RuntimeError)` — A launch that must not proceed, with a reason fit to show the user.
  - `class AnswerOutcome(Exception)` — A needs_manual / submitted_unconfirmed outcome, carrying its exit code.
- Public classes:
  - `class QueueState(StrEnum)` — The failure states ``herdr_queue_runner.py`` can name in its footer.
  - `class CopilotAIC` — Copilot AI-Credit spend read from one session event log.
  - `class CopilotTurnError` — One Copilot session's current, unread failure, or a problem reading it.
  - `class CopilotFirstWrite` — One Copilot session's time from session start to its first file write.
  - `class OutcomeState(StrEnum)` — States an ``answer``/``handoff``/``gate`` outcome JSON can carry.
  - `class PromptReceiptBaseline` — Pre-prompt log boundary: one file for pi/Copilot, rollout sizes for codex.
- Public functions:
  - `worker_gh_config_dir() -> Path` — An empty ``GH_CONFIG_DIR`` for worker tabs, so ``gh`` and the ``gh auth git-credential`` push helper find no hosts.
  - `worker_git_config_path() -> Path` — The worker git config, beside the empty ``GH_CONFIG_DIR``.
  - `reset_worker_gh_config_dir() -> None` — Recreate the worker ``GH_CONFIG_DIR`` empty and publish its git config.
  - `worker_env_pairs(slug: str, cwd: str) -> list[str]` — The env pairs that mark a worker tab for the guard's worker policy and strip its gh and push credentials (see ``worker_policy``).
  - `copilot_worker_path() -> str` — Put the installed toolkit scripts first for Copilot worker commands.
  - `foreman_capture_file(slug: str) -> Path` — The worker's digest-capture file for a handoff launch.
  - `foreman_capture_env(slug: str) -> str` — The env pair that points a handoff worker at its capture file.
  - `launch_log_file() -> Path` — The launch ledger: one JSONL record per completed launch.
  - `is_inside_git_repo(path: Path) -> bool` — Check whether a path is inside any git repository.
  - `require_herdr_env(env: dict[str, str] | os._Environ[str]) -> None` — Refuse unless this process is inside a herdr-managed pane.
  - `resolve_launch_target(args: argparse.Namespace) -> None` — Fill ``args.kind`` and ``args.model`` from the per-machine defaults.
  - `check_launchable(*, slug: str) -> None` — Refuse a launch for an item no worker may take, or no item at all.
  - `canonical_prefix(prefix: str) -> str` — Slug-head form used in prompts, labels, state and comparisons.
  - `build_tab_argv(*, cwd: str, label: str, kind: str = 'pi', handoff_slug: str | None = None, worker_slug: str | None = None) -> list[str]` — `herdr tab create` argv.
  - `agent_name_for(label: str) -> str` — The herdr agent name derived from a tab label.
  - `build_tab_list_argv() -> list[str]` — `herdr tab list` argv.
  - `build_agent_list_argv() -> list[str]` — `herdr agent list` argv.
  - `build_agent_start_argv(*, name: str, pane: str, model: str | None, kind: str = 'pi', session_id: str | None = None, allow_all_tools: bool = True, writable_roots: list[str] | None = None, reasoning_effort: str | None = None) -> list[str]` — `herdr agent start` argv, with flags passed through after a bare ``--``.
  - `worker_prompt(slug: str, kind: str = 'pi', handoff: bool = False, worktree: str | None = None) -> str` — One worker, one item, unattended.
  - `parse_tab_list(listing: dict[str, object]) -> list[dict[str, object]]` — Tabs out of a `herdr tab list` envelope; [] on anything unexpected.
  - `live_tab_ids_with_label(label: str) -> list[str]` — Ids of every live tab carrying exactly ``label``.
  - `parse_agent_names(listing: dict[str, object]) -> list[str]` — Agent names out of a `herdr agent list` envelope; [] on anything unexpected.
  - `parse_agent_listing_strict(listing: dict[str, object]) -> list[dict[str, object]]` — Agent records out of `herdr agent list`, strict; refuse a malformed envelope.
  - `agy_brain_dir() -> Path` — Where the Antigravity CLI keeps one directory per conversation.
  - `run_watch_state_path(run: str) -> Path` — The one fixed watch-state file for ``run``.
  - `worker_session_file(info: dict[str, str], pane: str) -> Path | None` — The worker's pi session file, from live agent metadata then the ledger.
  - `copilot_session_dir() -> Path` — Where Copilot's CLI keeps one directory per session.
  - `copilot_events_path(session_id: str | None) -> Path | None` — Copilot's event-log path for ``session_id``; else None.
  - `copilot_events_file(session_id: str | None) -> Path | None` — Copilot's own event log for ``session_id``; else None.
  - `copilot_session_aic(session_id: str | None, *, allow_open_first_turn: bool = False) -> CopilotAIC` — Sum one Copilot session's native AI Credits from its event log.
  - `copilot_turn_error(session_id: str | None) -> CopilotTurnError | None` — The session log's current failed turn; None when it names none.
  - `copilot_first_write(session_id: str | None) -> CopilotFirstWrite` — Time from one Copilot session's start to its first file write.
  - `build_agent_get_argv(name: str) -> list[str]` — `herdr agent get` argv; the single-agent payload nests under result.agent.
  - `build_pane_send_keys_argv(pane: str, keys: list[str]) -> list[str]` — `herdr pane send-keys` argv, one key per trailing element.
  - `parse_agent_get(listing: dict[str, object]) -> dict[str, str] | None` — Status, pane, tab and pi session path out of a `herdr agent get` envelope.
  - `validate_answer_text(text: str) -> None` — Refuse --text outside the accepted contract (printable ASCII, single spaces, no leading/trailing space, at most 120 chars, not blank).
  - `answer_channel_dir(session_file: Path | str) -> Path` — The answer directory pi's question tool watches for one session file.
  - `match_label(answer: str, labels: list[str]) -> int | None` — The 0-based index of the one listed label ``answer`` names, else None.
  - `load_backlog_items() -> list[dict[str, object]]` — Every backlog item, archived ones included, read fresh from the store.
  - `parse_tab_get(listing: dict[str, object]) -> dict[str, object] | None` — Label and pane count out of a `herdr tab get` envelope; None if malformed.
  - `wait_agent_deregistered(name: str, *, retry_advice: str) -> None` — Poll until no live agent carries ``name``, bounded; refuse if it persists.
  - `resolve_worker_cwd(slug: str) -> str` — The item's repository main checkout, as a worker tab's starting cwd.
  - `prepare_worker_worktree(slug: str) -> str` — Validate one item and bootstrap its exact worktree before agent startup.
  - `codex_writable_roots() -> list[str]` — Runtime paths a backlog worker writes outside its worktree.
  - `spawn_in_new_tab(*, cwd: str, label: str, prompt: str, model: str | None, kind: str = 'pi', session_id: str | None = None, allow_all_tools: bool = True, writable_roots: list[str] | None = None, handoff_slug: str | None = None, launch_slug: str | None = None, launch_kind: str = 'worker', launch_budget: int | None = None, reasoning_effort: str | None = None) -> dict[str, object]` — Create a tab, start an agent in it, and hand it its prompt.
  - `herdr(argv: list[str], *, timeout: float | None = None) -> dict[str, object]` — Run a herdr command; ``timeout`` bounds one call for deadline-bound callers.
  - `read_pane_text(pane: str, *, source: str = 'visible') -> str` — Read a pane's terminal snapshot via `herdr pane read`.
  - `trust_prompt_refusal(*, cwd: str, kind: str, exc: RefusedError) -> RefusedError` — Report an untrusted workspace as a *possible* cause of an agy startup block.
  - `agy_history_path() -> Path` — agy's own record of submitted prompts (``AGY_CONFIG_DIR/history.jsonl``).
  - `agy_history_baseline(path: Path | None = None) -> tuple[int, tuple[int, int] | None, int]` — ``(offset, (st_dev, st_ino) | None, in_flight_bytes)``, taken pre-send.
  - `agy_prompt_delivered(prompt: str, workspace: str, baseline: tuple[int, tuple[int, int] | None, int], *, path: Path | None = None) -> bool` — Whether agy recorded ``prompt`` for ``workspace`` after ``baseline``.
  - `probe_agy_login(*, run_command: Callable[..., subprocess.CompletedProcess[str]] | None = None, timeout_s: float = AGY_LOGIN_PROBE_TIMEOUT_S) -> None` — Refuse unless `agy usage` exits 0 -- exit status is the whole signal.
  - `check_agy_login() -> None` — Refuse launch unless agy can authenticate (see :func:`probe_agy_login`).
  - `trust_agy_dir(dir_path: str) -> None` — Ensure agy's trustedWorkspaces lists ``dir_path`` before an agy launch.
  - `prune_agy_trust_entries() -> None` — Best-effort prune of vanished agy trusted-workspace entries.
  - `prompt_receipt_baseline(*, kind: str, name: str, session_id: str | None = None, marker: str | None = None, timeout_s: float = PROMPT_RECEIPT_TIMEOUT_S, poll_interval_s: float = PROMPT_RECEIPT_POLL_INTERVAL_S) -> PromptReceiptBaseline` — Capture log state before anything was submitted.
  - `pi_prompt_delivered(prompt: str, baseline: PromptReceiptBaseline) -> bool` — Whether pi's own session log carries the prompt after the baseline.
  - `copilot_prompt_delivered(prompt: str, baseline: PromptReceiptBaseline) -> bool` — Whether Copilot's event log carries the prompt after the baseline.
  - `codex_prompt_delivered(prompt: str, baseline: PromptReceiptBaseline) -> bool` — Whether a new or grown rollout carries this probe's unique marker.
  - `confirm_session_prompt_receipt(*, kind: str, tab: str, prompt: str, baseline: PromptReceiptBaseline, timeout_s: float = PROMPT_RECEIPT_TIMEOUT_S, poll_interval_s: float = PROMPT_RECEIPT_POLL_INTERVAL_S) -> None` — Wait for a structured receipt; never resend or read a pane.
  - `confirm_agy_prompt_receipt(*, pane: str, tab: str, prompt: str, workspace: str, baseline: tuple[int, tuple[int, int] | None, int], timeout_s: float = PROMPT_RECEIPT_TIMEOUT_S, poll_interval_s: float = PROMPT_RECEIPT_POLL_INTERVAL_S, history_path: Path | None = None) -> None` — Wait for agy to record the prompt it was handed; never re-send it.
  - `build_run_status(run: str) -> dict[str, object]` — The run's live state as JSON, with each item's ``commit_approval``.
  - `build_parser() -> argparse.ArgumentParser` — Build the CLI parser; usage errors carry ``reason=usage`` via the contract parser class.
- Subcommand handlers: `cmd_watch`, `cmd_answer`, `cmd_grant`, `cmd_approve`, `cmd_handoff`, `cmd_gate`, `cmd_close`, `cmd_launch`, `cmd_probe`, `cmd_authority_grant`, `cmd_authority_check`, `cmd_authority_show`, `cmd_authority_revoke`, `cmd_next`, `cmd_park`, `cmd_unpark`, `cmd_run_status`, `cmd_run_add`, `cmd_run_remove`
- Tested by: `test/test_copilot_author_model.py`, `test/test_foreman_authority.py`, `test/test_foreman_queue.py`, `test/test_foreman_watch_check.py`, `test/test_herdr_queue_runner.py`, `test/test_herdr_queue_runner_footer.py`, `test/test_herdr_watch_answer.py`, `test/test_migration_lock_adoption.py`, `test/test_work_tracker_mutation.py`, `test/test_worker_policy.py`, `test/test_worker_run_metrics.py`

### `agent-scripts/link_drift_check.py`

SessionStart hook + CLI: flag when a managed symlink on this machine no longer points where links.toml says it should.

- Installed at: `~/.agent-toolkit/scripts/link_drift_check.py` (all harnesses)
- Entrypoint: not executable, `#!/usr/bin/env python3`
- CLI (`argparse`): Flag managed symlinks that no longer point where links.toml says they should.
  - `--quiet/-q`
  - `--verbose/-v`
- Subcommands:
  - `check` — print a line per drifted bucket (default)
- Environment: `XDG_CACHE_HOME`
- Filesystem constants:
  - `REPO = Path(__file__).resolve().parents[1]`
- Depends on: `cli_common.py`, `link_inspect.py`
- Public functions:
  - `build_parser() -> argparse.ArgumentParser`
- Subcommand handlers: `cmd_check`
- Tested by: `test/test_link_drift_check.py`

### `agent-scripts/link_inspect.py`

link_inspect.py — link inspection, path classification, drift finding, and the self-contained audit assembly for install.py's ``--check-links`` audit and link_drift_check.py's SessionStart hook.

- Installed at: `~/.agent-toolkit/scripts/link_inspect.py` (all harnesses)
- Entrypoint: not executable, `#!/usr/bin/env python3`
- CLI: none (library module).
- Environment: `WSL_DISTRO_NAME`
- Depends on: `agent_toolkit_paths.py`, `harness_spec.py`
- Public classes:
  - `class LinkSpec` — One row of ``links.toml``: a repo file and where it gets linked.
  - `class ManagedDirSpec` — One row of ``links.toml``: a directory this repo owns exclusively.
  - `class ComposedCopyBaseline` — Strict ownership record for one composed-instructions destination.
  - `class LinkFinding` — One render-free audit finding with structured, kind-specific facts.
  - `class LinkAuditResult` — What one full link audit produced: typed findings plus the aggregates that are deliberately *not* findings (see :func:`check_applicable_links` for ``foreign``).
- Public functions:
  - `retired_dest_paths(home: Path) -> set[Path]` — Return :data:`RETIRED_LINK_DESTS` expanded against ``home``.
  - `expand_dest(dest: str, home: Path) -> Path` — Expand a ``links.toml`` destination against ``home``.
  - `is_symlink(path: Path) -> bool` — Return whether ``path`` is a symlink, catching OSError when unreadable.
  - `path_exists(path: Path) -> bool` — Return whether ``path`` exists, catching OSError when unreadable.
  - `link_target(dest: Path) -> Path` — Return what ``dest`` points at, as an absolute path.
  - `same_path(left: Path, right: Path) -> bool` — Compare two paths that may or may not exist, ignoring symlinked parents.
  - `implied_repo_root(target: Path, relative_src: str) -> Path | None` — Return the repo root ``target`` implies, if it ends with ``relative_src``.
  - `is_repo_checkout(root: Path) -> bool` — Return whether ``root`` looks like a checkout of this repo family — the standalone agent-toolkit checkout or the dotfiles repo checkout it ships inside.
  - `is_agent_toolkit_checkout(root: Path) -> bool` — Return whether ``root`` is an agent-toolkit checkout specifically.
  - `same_file_in_moved_checkout(live: Path, recorded: Path) -> bool` — Whether ``live`` is ``recorded``'s file after this repo's checkout moved.
  - `is_main_checkout(root: Path) -> bool` — Return whether ``root`` is the repo's primary checkout, not a worktree.
  - `load_links(path: Path) -> list[LinkSpec]` — Parse ``links.toml`` into an ordered list of link specs.
  - `load_managed_dirs(path: Path) -> list[ManagedDirSpec]` — Parse the ``[[managed_dir]]`` rows declaring directories we own exclusively.
  - `detect_wsl(system: str) -> bool` — Return whether this is a WSL kernel (as opposed to native Linux).
  - `manifest_path(home: Path) -> Path` — Return the history-manifest path installs write under ``home``.
  - `read_manifest_entries(path: Path) -> list[dict[str, object]]` — Read every recorded entry from a history manifest, oldest first.
  - `is_valid_composed_sha256(digest: object) -> TypeGuard[str]` — Return whether an object is a lowercase 64-character SHA-256.
  - `inspect_composed_copy_manifest(manifest_path: Path, dest: Path) -> ComposedCopyBaseline` — Inspect exact-destination copy history for drift-safe composition.
  - `format_path(path: Path, home: Path) -> str` — Render ``path`` with the home directory shortened back to ``~``.
  - `link_applies(spec: LinkSpec, *, harnesses: Iterable[str], is_mac: bool, is_linux: bool, is_wsl: bool, profile: str) -> bool` — Return whether ``spec`` should be linked for this machine/options.
  - `iter_concrete_links(spec: LinkSpec, *, repo_root: Path, home: Path) -> Iterator[tuple[Path, Path, str]]` — Expand one ``links.toml`` row into concrete ``(src, dest, relative_src)`` triples.
  - `dir_applies(dir_spec: ManagedDirSpec, specs: Sequence[LinkSpec], *, repo_root: Path, home: Path, harnesses: Iterable[str], is_mac: bool, is_linux: bool, is_wsl: bool, profile: str) -> bool` — Return whether a declared directory is in scope for this run.
  - `gather_links(specs: Sequence[LinkSpec], *, repo_root: Path, home: Path, harnesses: Iterable[str], is_mac: bool, is_linux: bool, is_wsl: bool, profile: str) -> list[tuple[Path, Path, str, bool]]` — Expand every ``links.toml`` row into concrete triples, once per run.
  - `collect_link_findings(*, repo_root: Path, home: Path, harnesses: Iterable[str], is_mac: bool, is_linux: bool, is_wsl: bool, profile: str, manifest_file: Path, report_uninstalled: bool = True, force_uninstalled: bool = False, specs: Sequence[LinkSpec] | None = None, managed_dirs: Sequence[ManagedDirSpec] | None = None) -> LinkAuditResult` — Run the full read-only link audit and return typed findings.
  - `render_findings(findings: Iterable[LinkFinding], format_path: Callable[[Path], str], *, repo_root: Path | None = None) -> dict[str, list[str]]` — Render typed findings into the audit's bucket-of-messages shape.
  - `audit_links(*, repo_root: Path, home: Path, harnesses: Iterable[str], is_mac: bool, is_linux: bool, is_wsl: bool, profile: str, manifest_file: Path, format_path: Callable[[Path], str], report_uninstalled: bool = True, force_uninstalled: bool = False, specs: Sequence[LinkSpec] | None = None, managed_dirs: Sequence[ManagedDirSpec] | None = None) -> tuple[dict[str, list[str]], dict[Path, int], int]` — Run the full read-only link audit and return its findings as plain data.
  - `personal_instructions_path(home: Path) -> Path` — The user-authored overlay: ``<toolkit-root>/personal-instructions.md``.
  - `composed_instructions_path(home: Path) -> Path` — Where install writes core + overlay: ``<toolkit-root>/generated/``.
  - `compose_instructions(core_text: str, overlay_text: str) -> str` — Core, the do-not-edit marker, then the overlay, each unmodified.
  - `instructions_source(repo_root: Path, home: Path) -> Path` — What the instruction destinations link: the composed file when an overlay exists (any entry at its path, so a non-file there fails loudly at compose time instead of silently linking bare core), else the core.
  - `personal_overlay_composed_target(home: Path) -> Path` — The file dotfiles actually composes and links ``PERSONAL_OVERLAY_SRC_REL``'s destinations to while it still provisions them on a machine with both repos checked out; the audit accepts it as correct until then.
  - `read_regular_file(path: Path) -> tuple[str, bytes | None, str | None]` — Read a regular file while distinguishing absence, special paths, and errors.
  - `check_composed_instructions(links: Iterable[tuple[Path, Path, str, bool]], *, repo_root: Path, home: Path, manifest_file: Path) -> list[LinkFinding]` — Flag a composed instructions file that no longer matches core + overlay.
  - `scan_importers(import_dir: Path, module_name: str) -> list[str]` — Return the installed modules in ``import_dir`` that import ``module_name``.
  - `check_applicable_links(links: Sequence[tuple[Path, Path, str, bool]], *, repo_root: Path, manifest_entries: Iterable[dict[str, object]] = (), report_uninstalled: bool = False, home: Path | None = None, specs: Sequence[LinkSpec] | None = None, force_uninstalled: bool = False) -> tuple[list[LinkFinding], dict[Path, int]]` — Report inconsistencies on destinations in scope for this machine.
  - `dead_links_into(repo_root: Path, known: set[Path]) -> list[Path]` — Dead symlinks into ``repo_root`` beside a ``links.toml`` destination.
  - `find_orphaned_links(links: Sequence[tuple[Path, Path, str, bool]], *, manifest_entries: Iterable[dict[str, object]], home: Path | None = None, repo_root: Path | None = None) -> list[Path]` — Return symlink destinations no current entry produces.
  - `is_orphan_owned(dest: Path, recorded_src: str) -> bool` — Whether an orphaned ``dest`` is still agent-toolkit's to remove.
  - `check_orphaned_links(links: Sequence[tuple[Path, Path, str, bool]], *, manifest_entries: Iterable[dict[str, object]], home: Path | None = None, repo_root: Path | None = None) -> list[LinkFinding]` — Return typed findings for symlinks that links.toml no longer produces.
  - `live_backup_paths(manifest_entries: Iterable[dict[str, object]]) -> set[Path]` — Return manifest-recorded backups that are still live ``--rollback`` payload.
  - `check_unmanaged_files(managed_dirs: Sequence[ManagedDirSpec], links: Sequence[tuple[Path, Path, str, bool]], *, home: Path, dir_applies: Callable[[ManagedDirSpec], bool], manifest_entries: Iterable[dict[str, object]] = ()) -> tuple[list[LinkFinding], int]` — Report foreign entries in directories ``links.toml`` owns exclusively.
- Tested by: `test/test_check_toolkit_paths.py`, `test/test_harness_spec.py`, `test/test_install.py`, `test/test_link_drift_check.py`, `test/test_link_inspect.py`, `test/test_orphan_disk_scan.py`, `test/test_orphan_moved_checkout.py`, `test/test_permission_matrix.py`, `test/test_pi_extension_links.py`, `test/test_work_tracker_forwarder.py`

### `agent-scripts/llm_backends.py`

llm_backends.py — shared subprocess plumbing for CLI-agent backends (agy, opencode, pi, copilot). Extracted from adversarial_review.py so work_tracker.py's recap generation can reuse the same process-lifecycle handling (timeouts, process-group kills, opencode JSON-event parsing) with its own timeout and model choices, without duplicating it.

- Installed at: `~/.agent-toolkit/scripts/llm_backends.py` (all harnesses)
- Entrypoint: not executable, `#!/usr/bin/env python3`
- CLI: none (library module).
- Environment: `CODEX_HOME`, `XDG_DATA_HOME`
- Depends on: `agent_toolkit_paths.py`, `cli_common.py`, `migration_lock.py`, `quota_status.py`, `worker_policy.py`
- Exceptions:
  - `class IsolationError(RuntimeError)` — A backend cannot be invoked because it does not meet the contract.
  - `class BackendError(Exception)` — A backend was invoked but failed (timeout or nonzero exit).
  - `class BackendTimeoutError(BackendError)` — A backend call failed because every attempt (initial + retries) timed out -- the specific silent-stall failure mode instrumentation exists to measure, distinct from a normal nonzero-exit or empty-output failure.
  - `class BackendPayloadSizeError(BackendError)` — A backend call was rejected before invocation because the payload exceeds the maximum size known to work reliably for that backend.
  - `class BackendToolUseError(BackendError)` — A backend answered with a tool-use transcript instead of a critique.
  - `class BackendModelPolicyError(BackendError)` — A backend rejected a model because the ACCOUNT cannot select models through the model flag -- an entitlement failure, not a bad model id.
  - `class BackendQuotaError(BackendError)` — A backend call failed because an account quota was exhausted.
  - `class BackendQuotaCooldownError(BackendError)` — Every candidate backend is inside a log-derived quota cooldown.
  - `class BackendToolPermissionDeniedError(BackendError)` — A backend's tool use was auto-denied, so it produced no output.
  - `class ImageValidationError(ValueError)` — An image request failed validation (path, count, size, or format).
- Public classes:
  - `class EligibilityCause(StrEnum)` — Typed cause for a backend's ineligibility, never derived from display text.
  - `class StagedImages` — Images copied into a unique per-invocation HOME-relative staging dir.
- Public functions:
  - `containment_available() -> bool` — Whether OS containment can actually be established on this host.
  - `containment_preflight(backend: str, mode: str = 'text-only', target_dir: Path | None = None) -> str | None` — Run the real containment wrapper with ``true`` before backend dispatch.
  - `daemon_listening(backend: str) -> bool` — Whether a daemon belonging to ``backend`` currently holds a listening socket.
  - `isolated_command_env(backend: str, *, mode: str = 'text-only', target_dir: Path | None = None) -> dict[str, str]` — Return runtime environment overrides required for ``build_isolated_command``.
  - `build_isolated_command(backend: str, prompt: str, *, model: str | None = None, mode: str = 'text-only', target_dir: Path | None = None, images: list[str] | None = None, expose_ro_extra: list[str] | None = None, codex_effort: str | None = None) -> list[str]` — Build the only command any caller may run for ``backend``.
  - `eligibility_report(mode: str = 'text-only', target_dir: Path | None = None) -> dict[str, dict[str, object]]` — Per-backend presence and contract eligibility, with a reason when not.
  - `classification_text(exc: BaseException) -> str` — The text a marker classifier should match a backend failure against.
  - `call_attribution(caller: str, run_id: str | None = None) -> Iterator[None]` — Attribute the backend calls made inside this scope to ``caller``.
  - `image_capable_backends() -> list[str]` — Backends in priority order that accept headless image input.
  - `validate_images(paths: list[str]) -> None` — Validate image paths before any backend runs.
  - `stage_images(paths: list[str]) -> StagedImages` — Copy ``paths`` into a unique HOME-relative staging dir for containment.
  - `image_argv(backend: str, paths: list[str]) -> list[str]` — The per-backend argv fragment attaching ``paths`` as images.
  - `check_prompt_size(prompt: str, max_bytes: int = GLOBAL_MAX_PROMPT_BYTES) -> None` — Raise :class:`BackendPayloadSizeError` if ``prompt`` exceeds ``max_bytes``.
  - `available_backends() -> list[str]` — Return the backends in :data:`BACKEND_PRIORITY` that are on ``PATH``.
  - `eligible_backends(mode: str = 'text-only') -> list[str]` — Backends that are installed AND meet the isolation contract, in priority order.
  - `resolve_backend(mode: str = 'text-only') -> str | None` — Return the highest-priority eligible backend, or ``None`` if none is.
  - `run_with_fallback(runner: 'Callable[[str], str]', *, backends: list[str] | None = None) -> tuple[str, str]` — Try each eligible backend in turn; return ``(backend, output)``.
  - `run_backend_command(cmd: list[str], timeout: float, backend: str | None = None) -> str` — Run a backend CLI command and return its critique/prose text.
  - `run_codex(prompt: str, *, model: str | None = None, timeout: float = 120, mode: str = 'text-only', target_dir: Path | None = None, images: list[str] | None = None, effort: str | None = None) -> str` — Run Codex CLI non-interactively and return its critique text.
  - `run_agy(prompt: str, *, model: str, timeout: float, mode: str = 'text-only', target_dir: Path | None = None) -> str` — Run the ``agy`` backend with the given model and return its text output.
  - `run_copilot(prompt: str, *, model: str | None, timeout: float, mode: str = 'text-only', target_dir: Path | None = None, images: list[str] | None = None) -> str` — Run the ``copilot`` backend and return its text output.
  - `run_pi(prompt: str, *, model: str | None, timeout: float, mode: str = 'text-only', target_dir: Path | None = None, images: list[str] | None = None) -> str` — Run Pi's headless mode and return its text output.
  - `run_opencode(prompt: str, *, model: str | None, timeout: float, mode: str = 'text-only', target_dir: Path | None = None) -> str` — Run opencode's default agent (no ``--agent`` override) and return its text output.
- Tested by: `test/test_adversarial_review.py`, `test/test_adversarial_review_panel.py`, `test/test_backend_isolation.py`, `test/test_backend_isolation_live.py`, `test/test_gen_interfaces.py`, `test/test_llm_backends.py`, `test/test_migration_lock_adoption.py`, `test/test_setup_check.py`, `test/test_timing.py`, `test/test_work_tracker.py`

### `agent-scripts/migration_lock.py`

Machine-wide migration lock: writers share it, the toolkit-home migrator owns it.

- Installed at: `~/.agent-toolkit/scripts/migration_lock.py` (all harnesses)
- Entrypoint: executable, `#!/usr/bin/env python3`
- CLI (`argparse`): Inspect or hold the machine-wide migration lock.
- Subcommands:
  - `status` — show lock path, mode, holder, observation count
  - `hold [--seconds <SECONDS>]` — hold the lock exclusively for N seconds (soak testing)
    - `--seconds` — seconds to hold (max 600) (default: 60.0)
  - `observations [--since <SINCE>]` — print recorded observations
    - `--since` — only observations at or after this ISO timestamp
- Filesystem constants:
  - `LOCK_RELPATH = Path('agent-toolkit') / 'migration.lock'`
  - `OBSERVATIONS_RELPATH = Path('agent-toolkit') / 'migration-observations.jsonl'`
- Depends on: `cli_common.py`, `failure_contract.py`
- Exceptions:
  - `class MigrationLockBusy(RuntimeError)` — A write was refused: the migration lock is held or unusable (ENFORCE only).
  - `class LockOrderError(RuntimeError)` — The migration lock was requested inside a store lock (a code bug).
  - `class LockModeError(RuntimeError)` — An exclusive/shared mix this lock does not support.
- Public functions:
  - `lock_path() -> Path`
  - `observations_path() -> Path`
  - `observe(site: str, outcome: str, detail: str, *, quiet: bool = False) -> None` — Record one observation; never raises and never takes the lock.
  - `note_store_lock_acquired() -> None`
  - `note_store_lock_released() -> None`
  - `shared(site: str, *, quiet: bool = False) -> Iterator[None]` — Admit one writer scope for ``site``; see the module docstring.
  - `exclusive(site: str, *, blocking: bool = True) -> Iterator[None]` — Hold the lock exclusively (the migrator).
  - `build_parser() -> argparse.ArgumentParser`
- Subcommand handlers: `cmd_status`, `cmd_hold`, `cmd_observations`
- Tested by: `test/test_foreman_land.py`, `test/test_guard_rails_claim.py`, `test/test_install.py`, `test/test_llm_backends.py`, `test/test_migration_lock.py`, `test/test_migration_lock_adoption.py`, `test/test_path_for_per_use.py`, `test/test_rename_transition.py`, `test/test_work_tracker_footer_subprocess.py`, `test/test_work_tracker_validate.py`

### `agent-scripts/notify.py`

Cross-platform agent notification dispatcher.

- Installed at: `~/.agent-toolkit/scripts/notify.py` (all harnesses)
- Entrypoint: executable, `#!/usr/bin/env python3`
- CLI (`argparse`): Cross-platform agent notification dispatcher for WSL, macOS, and Linux.
  - `--quiet/-q`
  - `--verbose/-v`
  - `positional_message` — notification body text (or raw Codex JSON payload) (nargs: ?)
  - `--title/-t` — notification title (default: 'Agent Notification') (default: Agent Notification)
  - `--message/-m` — notification body text (overrides positional message)
  - `--harness/-H` — originating harness name (e.g. Claude, Pi, AGY, OpenCode, Copilot, Codex)
  - `--icon/-i` — custom icon path or name
  - `--urgency/-u` — urgency level (default: normal) (choices: low, normal, critical; default: normal)
  - `--type` — notification event type (default: completed) (choices: completed, waiting_for_input, error; default: completed)
  - `--codex-payload` — explicit Codex JSON event payload from agent-turn-complete hook
- Environment: `TMUX`, `USER`, `WSL_DISTRO_NAME`, `WSL_INTEROP`
- Filesystem constants:
  - `ICONS_DIR = Path(__file__).resolve().parent.parent / 'claude' / 'icons'`
- Depends on: `agent_toolkit_paths.py`, `cli_common.py`, `harness_spec.py`
- Public functions:
  - `is_wsl() -> bool` — Detect whether running inside Windows Subsystem for Linux.
  - `get_harness_icon(harness: str | None, custom_icon: str | None = None) -> Path | None` — Resolve the icon file path for a given harness.
  - `sync_icons_to_windows() -> tuple[Path, str] | None` — Ensure all harness icons are synced to Windows AppData for native WinRT access.
  - `send_wsl_toast(title: str, message: str, harness: str | None = None, icon_path: Path | None = None, verbose: bool = False) -> bool` — Send a native Windows Toast notification from WSL via powershell.exe with branding.
  - `send_macos_notification(title: str, message: str, verbose: bool = False) -> bool` — Send a macOS desktop notification via osascript.
  - `send_linux_notification(title: str, message: str, icon_path: Path | None = None, urgency: str = 'normal', verbose: bool = False) -> bool` — Send a desktop notification on native Linux via notify-send.
  - `send_terminal_osc(title: str, message: str, verbose: bool = False) -> bool` — Emit OSC 777 and OSC 9 escape sequences to the controlling TTY.
  - `dispatch_notification(title: str, message: str, harness: str | None = None, icon: str | None = None, urgency: str = 'normal', event_type: str = 'completed', verbose: bool = False) -> None` — Route notification to terminal OSC and appropriate OS bridge with icon.
  - `parse_codex_payload(raw_payload: str, max_length: int = 200) -> str` — Extract a human-readable notification message from a Codex JSON event payload.
  - `build_parser() -> argparse.ArgumentParser`
- Tested by: `test/test_harness_feature_coverage.py`, `test/test_notify.py`

### `agent-scripts/opencode_trust.py`

Control per-session trust for the supported OpenCode permission plugin.

- Installed at: `~/.agent-toolkit/scripts/opencode_trust.py` (opencode)
- Entrypoint: not executable, `#!/usr/bin/env python3`
- CLI (`argparse`): Control per-session trust for the supported OpenCode permission plugin.
  - `operation` (choices: on, off, status)
  - `--session-id` (required)
- Filesystem constants:
  - `STATE_RELATIVE = Path('.local/state/agent-toolkit/trust-sessions')`
- Depends on: `cli_common.py`
- Public functions:
  - `state_path(session_id: str) -> Path`
  - `read_state(session_id: str) -> dict[str, object]`
  - `write_state(session_id: str, trusted: bool) -> None`
- Tested by: `test/test_opencode_trust.py`

### `agent-scripts/outlook_calendar.py`

outlook_calendar.py — CLI tool and agent interface for Windows Outlook Calendar via PowerShell COM.

- Installed at: `~/.agent-toolkit/scripts/outlook_calendar.py` (all harnesses)
- Entrypoint: executable, `#!/usr/bin/env python3`
- CLI (`argparse`): Outlook Calendar tool via PowerShell COM automation.
- Subcommands:
  - `list [--since <SINCE>] [--until <UNTIL>] [--days <DAYS>] [--limit <LIMIT>] [--json]` — List calendar events
    - `--since` — Start date (YYYY-MM-DD)
    - `--until` — End date (YYYY-MM-DD)
    - `--days` — Number of days from since/today
    - `--limit` — Max results (default: 50)
    - `--json` — Output JSON
  - `get --id <ID> [--json]` — Get appointment details by EntryID
    - `--id` — Outlook EntryID (required)
    - `--json` — Output JSON
- Depends on: `cli_common.py`
- Exceptions:
  - `class OutlookCalendarError(Exception)` — Raised when Outlook Calendar COM automation or PowerShell execution fails.
- Public functions:
  - `run_powershell_script(script: str, timeout: float = 20.0, runner: Callable[[str], str] | None = None) -> str` — Execute a PowerShell script block and return its raw stdout string.
  - `run_powershell_json(script: str, timeout: float = 20.0, runner: Callable[[str], str] | None = None) -> dict[str, object]` — Execute a PowerShell script and parse the returned JSON payload.
  - `get_calendar_events_range(start_date: date | None = None, end_date: date | None = None, limit: int = 50, runner: Callable[[str], str] | None = None) -> list[dict[str, object]]` — Query Outlook calendar appointments within a bounded date range.
  - `get_appointment(entry_id: str, runner: Callable[[str], str] | None = None) -> dict[str, object]` — Retrieve appointment details by EntryID.
- Tested by: `test/test_outlook_calendar.py`

### `agent-scripts/outlook_email.py`

outlook_email.py — CLI tool and agent interface for Windows Outlook via PowerShell COM.

- Installed at: `~/.agent-toolkit/scripts/outlook_email.py` (all harnesses)
- Entrypoint: executable, `#!/usr/bin/env python3`
- CLI (`argparse`): Outlook email tool via PowerShell COM automation.
- Subcommands:
  - `search [--query <QUERY>] [--sender <SENDER>] [--since <SINCE>] [--limit <LIMIT>] [--json]` — Search emails
    - `--query/-q` — Search text in subject or body
    - `--sender/-s` — Sender name or email
    - `--since` — Filter since date (YYYY-MM-DD)
    - `--limit` — Max results (default: 20)
    - `--json` — Output JSON
  - `draft --to <TO> [--cc <CC>] --subject <SUBJECT> --body <BODY> [--no-display] [--json]` — Create an email draft
    - `--to` — Recipient email (required)
    - `--cc` — CC recipient email
    - `--subject` — Email subject (required)
    - `--body` — Email body text (required)
    - `--no-display` — Do not pop modal window
    - `--json` — Output JSON
  - `get --id <ID> [--json]` — Get email details by EntryID
    - `--id` — Outlook EntryID (required)
    - `--json` — Output JSON
  - `recent [--since <SINCE>] [--limit <LIMIT>] [--json]` — Fetch recent correspondence
    - `--since` — Filter since date (YYYY-MM-DD)
    - `--limit` — Max results (default: 30)
    - `--json` — Output JSON
- Depends on: `cli_common.py`
- Exceptions:
  - `class OutlookError(Exception)` — Raised when Outlook COM automation or PowerShell execution fails.
- Public functions:
  - `run_powershell_script(script: str, timeout: float = 20.0, runner: Callable[[str], str] | None = None) -> str` — Execute a PowerShell script block and return its raw stdout string.
  - `run_powershell_json(script: str, timeout: float = 20.0, runner: Callable[[str], str] | None = None) -> dict[str, object]` — Execute a PowerShell script and parse the returned JSON payload.
  - `search_emails(query: str | None = None, sender: str | None = None, since: date | None = None, folder: int = 6, limit: int = 20, runner: Callable[[str], str] | None = None) -> list[dict[str, object]]` — Search Outlook emails in the specified folder matching criteria.
  - `create_draft(to: str, subject: str, body: str, cc: str | None = None, display: bool = True, runner: Callable[[str], str] | None = None) -> dict[str, object]` — Create a draft email in Outlook and optionally display inspector modal.
  - `get_email(entry_id: str, runner: Callable[[str], str] | None = None) -> dict[str, object]` — Retrieve detailed email content by EntryID.
  - `get_recent_correspondence(since: date | None = None, limit: int = 50, runner: Callable[[str], str] | None = None) -> list[dict[str, object]]` — Retrieve recent emails received in Inbox.
- Tested by: `test/test_outlook_email.py`

### `agent-scripts/permission_matrix.py`

Declarative bash-permission matrix shared by every harness's global seed.

- Installed at: `~/.agent-toolkit/scripts/permission_matrix.py` (all harnesses)
- Entrypoint: not executable, `#!/usr/bin/env python3`
- CLI: none (library module).
- Depends on: `harness_spec.py`
- Public classes:
  - `class Tier(StrEnum)` — Permission tier of a rule.
  - `class Rule` — One neutral permission rule.
  - `class PatternException` — Remove one named ALLOW pattern from one target.
  - `class TokenException` — A target's syntax cannot express ``token``: drop its ALLOW rules there.
- Public functions:
  - `pattern_violations(pattern: str) -> list[str]` — Return every grammar violation in one neutral pattern.
  - `validate(rules: tuple[Rule, ...] = RULES, exceptions: tuple[PatternException | TokenException, ...] = EXCEPTIONS) -> list[str]` — Return every violation in the matrix; ``[]`` when it is sound.
  - `rules_for(target: str, rules: tuple[Rule, ...] = RULES, exceptions: tuple[PatternException | TokenException, ...] = EXCEPTIONS) -> dict[Tier, tuple[str, ...]]` — Neutral patterns per tier for ``target``, in matrix order, exceptions applied.
  - `shared_allow(rules: tuple[Rule, ...] = RULES) -> frozenset[str]` — Every ALLOW pattern in the matrix, before any exception.
- Tested by: `test/test_gen_permissions.py`, `test/test_install.py`, `test/test_permission_matrix.py`

### `agent-scripts/quota_status.py`

quota_status.py — report every harness's account quota as one JSON shape.

- Installed at: `~/.agent-toolkit/scripts/quota_status.py` (all harnesses)
- Entrypoint: not executable, `#!/usr/bin/env python3`
- CLI (`argparse`): Report every harness's account quota as one JSON shape.
- Explicit exit codes: `2`
- Failure states: `agy-format-changed`, `codex-format-changed`, `interrupted`, `unclassified`, `usage`
- Depends on: `cli_common.py`, `failure_contract.py`, `statusline.py`
- Exceptions:
  - `class QuotaFormatError(Exception)` — A vendor quota source answered with a shape the adapter cannot map.
- Public classes:
  - `class QuotaState(StrEnum)` — Failure states for quota_status's CLI boundary.
- Public functions:
  - `codex_account_at_limit(*, spawn: Callable[[], subprocess.Popen[str]] = _spawn_codex, timeout: float = _CODEX_TIMEOUT_S) -> bool | None` — Whether the codex account is at its rate limit, or None if unknown.
  - `soonest_reset_remaining_seconds(backend: str, now: datetime, *, spawn: Callable[[], subprocess.Popen[str]] = _spawn_codex, timeout: float = _CODEX_TIMEOUT_S) -> int | None` — Seconds until ``backend``'s binding quota window resets, or None.
  - `build_parser() -> argparse.ArgumentParser`
- Tested by: `test/test_llm_backends.py`, `test/test_quota_status.py`

### `agent-scripts/rename_transition.py`

Temporary machinery for the clean-break renames: env fallbacks and store transforms.

- Installed at: `~/.agent-toolkit/scripts/rename_transition.py` (all harnesses)
- Entrypoint: not executable, `#!/usr/bin/env python3`
- CLI (`argparse`): Clean-break rename transition helpers (temporary).
- Subcommands:
  - `report [--session]` — list legacy env vars still set
  - `checklist <old> <new> --release <RELEASE> [--file <FILE>]` — print one rename's checklist
    - `--release` (required)
- Depends on: `agent_toolkit_paths.py`, `cli_common.py`, `migration_lock.py`
- Exceptions:
  - `class StoreFormatError(ValueError)` — An adapter could not recognise a store file's shape or version.
  - `class TransformError(RuntimeError)` — A store transform could not run; the message names the file.
- Public classes:
  - `class LegacyEnv` — One renamed environment variable: ``old`` is read only as a fallback.
  - `class StoreAdapter(Protocol)` — How the framework reads, versions and writes one store's files.
  - `class Transform` — Lift one store's data from ``from_version`` to ``to_version``.
  - `class StoreMove` — Rename one store directory inside a toolkit data domain.
- Public functions:
  - `family(old_template: str, new_template: str, members: Iterable[str], removed_after: str) -> tuple[LegacyEnv, ...]` — Expand a per-member variable family into explicit rows.
  - `validate_legacy_env(rows: Sequence[LegacyEnv] | None = None) -> None` — Raise ``ValueError`` on a duplicate, a self-map or an ``A -> B -> C`` chain.
  - `env(new: str, default: str | None = None, *, environ: Mapping[str, str] | None = None, rows: Sequence[LegacyEnv] | None = None) -> str | None` — Read ``new``, falling back to its old name with a once-per-process warning.
  - `legacy_env_report(environ: Mapping[str, str], *, rows: Sequence[LegacyEnv] | None = None) -> list[tuple[str, str]]` — Every ``(old, new)`` pair whose old name is set, sorted.
  - `report_main(*, session: bool, environ: Mapping[str, str] | None = None, rows: Sequence[LegacyEnv] | None = None) -> int` — Print the legacy-variable report; see the module docstring for modes.
  - `store_path(domain: str) -> Path` — Resolve a toolkit data domain for an adapter's ``discover``.
  - `validate_registry(adapters: Sequence[StoreAdapter] | None = None, transforms: Sequence[Transform] | None = None, *, moves: Sequence[StoreMove] | None = None) -> None` — Raise ``ValueError`` unless every store has one contiguous chain to current and every move is well-formed (known domain, unique name, single path segments, no shared, self or chained paths).
  - `pending_transforms(home: Path, *, adapters: Sequence[StoreAdapter] | None = None, transforms: Sequence[Transform] | None = None, moves: Sequence[StoreMove] | None = None) -> list[str]` — Unlocked, read-only preview: one "would move" line per pending move, then one "would apply" line per pending file.
  - `run_transforms(home: Path, *, dry_run: bool, adapters: Sequence[StoreAdapter] | None = None, transforms: Sequence[Transform] | None = None, moves: Sequence[StoreMove] | None = None) -> list[str]` — Run every pending store move, then bring every store file under ``home`` to its adapter's current version.
  - `checklist(old: str, new: str, release: str, *, files: Sequence[Path] | None = None) -> str` — Markdown checklist for one rename: the ledger items plus manual-edit hits.
  - `build_parser() -> argparse.ArgumentParser`
- Tested by: `agent-scripts/test_bootstrap.py`, `test/test_adversarial_review.py`, `test/test_gen_interfaces.py`, `test/test_install.py`, `test/test_migration_lock_adoption.py`, `test/test_rename_transition.py`

### `agent-scripts/seed_hook_subset_guard.py`

seed_hook_subset_guard.py — refuse a commit that drops a seed's SessionStart hook groups.

- Installed at: `~/.agent-toolkit/scripts/seed_hook_subset_guard.py` (all harnesses)
- Entrypoint: not executable, `#!/usr/bin/env python3`
- CLI (`argparse`): refuse a commit that drops a seed's SessionStart hook groups
  - `--repo-root` — repository root (default: git's toplevel of the cwd)
- Depends on: `cli_common.py`
- Public functions:
  - `check_path(repo_root: Path, path: str) -> tuple[str | None, str | None]` — Return ``(failure_message, skip_note)`` for one seed path — exactly one is non-None.
- Tested by: `test/test_seed_hook_subset_guard.py`

### `agent-scripts/sessionstart_checks.py`

sessionstart_checks.py — run the SessionStart context checks concurrently.

- Installed at: `~/.agent-toolkit/scripts/sessionstart_checks.py` (all harnesses)
- Entrypoint: not executable, `#!/usr/bin/env python3`
- CLI: none (library module).
- Public functions:
  - `foreign_script(command: str) -> str | None` — Return the origin-repo script a check command runs, or None if none.
  - `run_checks(checks: list[tuple[str, int]] | None = None) -> str` — Run all checks concurrently, returning their outputs concatenated in the original list order — not completion order — so the session-start context stays stable and reviewable run over run.
- Tested by: `test/test_check_toolkit_paths.py`, `test/test_sessionstart_checks.py`

### `agent-scripts/settings_seed.py`

Copy-once settings seeding, adoption, reseed, and drift detection.

- Installed at: `~/.agent-toolkit/scripts/settings_seed.py` (all harnesses)
- Entrypoint: not executable, `#!/usr/bin/env python3`
- CLI: none (library module).
- Depends on: `cli_common.py`
- Public classes:
  - `class CommandOutcome(Protocol)` — Duck-type of install.CommandResult, what an injected run_command returns.
- Public functions:
  - `json_key_drift(seed: dict[str, object], live: dict[str, object]) -> list[str]` — Return the top-level keys whose values differ between seed and live.
  - `settings_drift_keys(seed: dict[str, object], live: dict[str, object]) -> list[str]` — Return top-level keys whose values differ, with Claude's ``permissions.allow``/``deny``/``ask`` rule lists compared unordered.
  - `is_herdr_entry(entry: object, home: Path | None = None) -> bool` — Whether a hook entry runs a script herdr installed and manages.
  - `split_hook_entries(data: dict[str, object], *, layout: str, home: Path | None = None, matches: Callable[[object], bool] | None = None) -> tuple[dict[str, object], dict[str | None, dict[str, list[object]]]]` — Return ``(document without matched entries, the removed groups by section)``.
  - `filter_hook_entries(data: dict[str, object], *, layout: str, home: Path | None = None, matches: Callable[[object], bool] | None = None) -> dict[str, object]` — The document without the hook entries ``matches`` selects.
  - `preserve_herdr_entries(seed_text: str, live_text: str, *, layout: str, home: Path | None = None) -> str | None` — Return ``seed_text`` carrying live's herdr entries — what a seed->live write publishes, so a reseed refreshes our entries without deleting herdr's.
  - `describe_agy_hooks_drift(seed: Path, live: Path, *, home: Path | None = None) -> str` — Describe how a live agy hooks.json diverged from its seed.
  - `opencode_bypass_drift(seed: dict[str, object], live: dict[str, object]) -> list[str]` — Return curated bypass patterns allowed live but absent from the seed.
  - `describe_settings_drift(seed: Path, live: Path, *, home: Path | None = None) -> str` — Describe how a live settings.json diverged from its seed, ignoring herdr's own hook entries.
  - `describe_opencode_drift(seed: Path, live: Path) -> str` — Describe how a live opencode.jsonc diverged from its seed.
  - `describe_vscode_drift(seed: Path, live: Path) -> str` — Describe how a live VS Code settings/keybindings file diverged from its seed.
  - `seed_file(ctx: Context, seed: Path, dest: Path, *, skip_label: str, drift: Callable[[Path, Path], str], adopt_drift: Callable[[str, str], str] | None = None, adopt_blocker: Callable[[Context, Path, Path, str, str], str | None] | None = None, hook_layout: str | None = None, hook_guard: Callable[[Path], bool] | None = None, run_command: Callable[..., CommandOutcome]) -> str` — Copy ``seed`` to ``dest`` once, merge missing hook entries, or report drift.
- Tested by: `test/test_gen_permissions.py`, `test/test_herdr_hook_ownership.py`, `test/test_install.py`, `test/test_settings_seed.py`

### `agent-scripts/settings_seed_drift_check.py`

SessionStart hook + CLI: detect (and optionally fix) drift between the live ``~/.claude/settings.json`` / ``~/.config/opencode/opencode.jsonc`` / ``~/.pi/agent/settings.json`` / ``~/.gemini/config/hooks.json`` / (under WSL) the Windows-side VS Code ``settings.json`` and ``keybindings.json`` and their seeds in this repo.

- Installed at: `~/.agent-toolkit/scripts/settings_seed_drift_check.py` (all harnesses)
- Entrypoint: executable, `#!/usr/bin/env python3`
- CLI (`argparse`): no `description=` set
  - `--quiet/-q`
  - `--verbose/-v`
- Subcommands:
  - `check [--hook]`
    - `--hook` — SessionStart-hook mode: print the same messages but always exit 0 (a hook must never fail the session)
  - `fix`
  - `sync-to-seed [--repo-root <REPO_ROOT>]`
  - `push-vscode [--repo-root <REPO_ROOT>] [--yes]`
- Environment: `PATH`
- Filesystem constants:
  - `HOME = Path.home()`
  - `REPO_ROOT = Path(__file__).resolve().parents[1]`
  - `PROFILE_MARKER = HOME / '.local' / 'state' / 'agent-toolkit' / 'profile'`
- Depends on: `cli_common.py`, `settings_seed.py`
- Exceptions:
  - `class DriftCheckError(Exception)` — Raised when drift checking can't proceed (parse failure, not a missing file).
- Public functions:
  - `resolve_profile() -> str` — Return "work" if this machine is work-provisioned, else "personal".
  - `settings_seed_path(root: Path | None = None) -> Path` — Return the seed settings.json path for this machine's profile, under ``root`` (default the ``REPO_ROOT`` module constant — resolved at call time, not bound at import, so callers that don't pass ``root`` still pick up a patched/overridden ``REPO_ROOT``).
  - `opencode_seed_path(root: Path | None = None) -> Path | None` — Return the opencode.jsonc seed path under ``root``, or None on a work machine.
  - `vscode_seed_path(name: str, root: Path | None = None) -> Path` — Return the seed path for a VS Code file (``settings.json`` or ``keybindings.json``) under ``root``.
  - `agy_hooks_seed_path(root: Path | None = None) -> Path` — Return the agy hooks.json seed path under ``root``.
  - `pi_seed_path(root: Path | None = None) -> Path` — Return the pi settings.json seed path under ``root``.
  - `settings_drift(seed: Path, live: Path) -> list[str]` — Return the non-cosmetic settings.json keys that diverged, or [] if either file is missing.
  - `opencode_drift(seed: Path, live: Path) -> str` — Return a drift description for opencode.jsonc non-cosmetic keys, or "".
  - `pi_settings_drift(seed: Path, live: Path) -> list[str]` — Return the dotted-path pi seed keys (such as ``retry.maxRetries``) missing from the live file, or [] if either file is missing.
  - `vscode_drift(seed: Path, live: Path) -> str` — Describe how a live VS Code settings.json/keybindings.json diverged from its seed, or "" if there's nothing to compare or nothing drifted.
- Subcommand handlers: `cmd_check`, `cmd_fix`, `cmd_sync_to_seed`, `cmd_push_vscode`
- Tested by: `test/test_install.py`, `test/test_settings_seed_drift_check.py`

### `agent-scripts/setup_check.py`

Check that this machine's agent-toolkit install works, then say what to type first.

- Installed at: `~/.agent-toolkit/scripts/setup_check.py` (all harnesses)
- Entrypoint: not executable, `#!/usr/bin/env python3`
- CLI (`argparse`): Check this machine's agent-toolkit install, then say what to type first.
  - `--models` — also call each review model once (uses your model quota)
  - `--quiet/-q`
  - `--verbose/-v`
- Environment: `GUARD_RAILS_OFF`, `SHELL`
- Filesystem constants:
  - `REPO = Path(__file__).resolve().parents[1]`
- Explicit exit codes: `1`, `2`
- Failure states: `interrupted`, `unclassified`, `usage`
- Depends on: `cli_common.py`, `failure_contract.py`, `harness_spec.py`, `link_inspect.py`, `llm_backends.py`, `settings_seed_drift_check.py`
- Public classes:
  - `class Check` — One reported line.
- Public functions:
  - `check_python() -> Check` — Check the ``python3`` that hooks will run, not the one running this.
  - `set_up_harnesses(specs: Sequence[link_inspect.LinkSpec], home: Path) -> list[str]` — Agents with an installed link of their own, working or not.
  - `check_harnesses(names: Sequence[str], startable: Sequence[str]) -> list[Check]` — Report which agents are set up, and which of those can start.
  - `check_links(specs: Sequence[link_inspect.LinkSpec], home: Path, names: Sequence[str], verbose: bool) -> list[Check]` — Run the shared link audit for the agents that are set up.
  - `check_guard(harness: str, home: Path) -> Check` — Check that ``harness``'s guard is registered and refuses what it should.
  - `check_copilot_version() -> Check` — Warn when Copilot is too old to show why a hook refused a call.
  - `check_copilot_work() -> Check` — Check that a new terminal knows ``copilot-work``.
  - `check_review_sandbox() -> list[Check]` — Report the missing-sandbox fallback, and stay silent when sandboxed.
  - `check_models() -> list[Check]` — Call every review model once through ``adversarial_review.py probe``.
  - `first_steps(startable: Sequence[str], alias_works: bool) -> list[str]` — What to type first, for the agents that can start.
  - `build_parser() -> argparse.ArgumentParser`
- Tested by: `test/test_setup_check.py`

### `agent-scripts/stale_cache_check.py`

Claude Code UserPromptSubmit hook: stop one prompt that would resend a large context whose prompt cache has certainly expired.

- Installed at: `~/.agent-toolkit/scripts/stale_cache_check.py` (all harnesses)
- Entrypoint: not executable, `#!/usr/bin/env python3`
- CLI (`argparse`): Claude Code UserPromptSubmit hook: block one prompt that would resend a large context whose prompt cache has expired.
  - `--quiet/-q`
  - `--verbose/-v`
- Environment: `STALE_CACHE_CHECK`, `STALE_CACHE_MIN_TOKENS`, `STALE_CACHE_STATE_DIR`
- Depends on: `cli_common.py`
- Exceptions:
  - `class Unrecognised(Exception)` — The input or transcript has a shape this check does not understand.
- Public classes:
  - `class Snapshot` — The last main-session API call in the transcript tail.
- Public functions:
  - `read_snapshot(transcript: Path) -> Snapshot | None` — The last main-session call in the transcript's tail, or None when the whole transcript holds none yet.
  - `is_cold(snapshot: Snapshot, now: datetime, min_tokens: int) -> bool` — Whether the snapshot's cache has certainly expired, on a large context.
  - `claim(state_dir: Path, session_id: str, message_id: str) -> bool` — Record that this call was warned about; False if it already was.
  - `decide(hook_input: object, now: datetime) -> dict[str, str] | None` — The JSON object to print for this hook input, or None to stay silent.
- Tested by: `test/test_stale_cache_check.py`

### `agent-scripts/standup.py`

standup.py — /standup skill CLI and read-only fetch service.

- Installed at: `~/.agent-toolkit/scripts/standup.py` (all harnesses)
- Entrypoint: not executable, `#!/usr/bin/env python3`
- CLI (`argparse`): /standup skill CLI
  - `--quiet/-q`
  - `--verbose/-v`
- Subcommands:
  - `fetch [--date <DATE>]` — gather all sources as JSON
    - `--date` — override reference date (YYYY-MM-DD) — for re-running after a gap (holiday, PTO) where the default last-working-day boundary would miss it
- Explicit exit codes: `1`
- Depends on: `agent_toolkit_paths.py`, `cli_common.py`, `standup_adapters.py`
- Exceptions:
  - `class StandupConfigError(Exception)` — Raised when caller-supplied standup configuration is invalid.
- Public classes:
  - `class StandupConfig`
  - `class StandupPaths`
  - `class SkippedSource`
  - `class StandupSources`
  - `class StandupReport`
- Public functions:
  - `standup_data_dir() -> Path`
  - `config_file() -> Path`
  - `backlog_file() -> Path`
  - `canonical_pending_file() -> Path`
  - `today() -> str`
  - `last_working_day(ref: date) -> date`
  - `find_previous_standup(before: date, standup_data_dir: Path | None = None) -> dict[str, str] | None`
  - `load_config(config_file: Path | None = None) -> dict[str, object]`
  - `load_canonical_pending(pending_file: Path | None = None) -> list[dict[str, object]]` — Read-only view of work_tracker.py's pending-items store.
  - `git_commits(repos: list[str], since_days: int) -> tuple[list[dict[str, str]], list[SkippedSource]]`
  - `backlog_items(prefixes: list[str], recent_done_days: int, backlog_file: Path | None = None) -> tuple[list[dict[str, object]], list[dict[str, object]], list[dict[str, object]], list[SkippedSource]]`
  - `fetch_standup(config: StandupConfig, sources: StandupSources, *, paths: StandupPaths, reference_date: date | None = None) -> StandupReport`
- Subcommand handlers: `cmd_fetch`
- Tested by: `test/test_standup.py`

### `agent-scripts/standup_adapters.py`

standup_adapters.py — provider-agnostic adapter interfaces for /standup.

- Installed at: `~/.agent-toolkit/scripts/standup_adapters.py` (all harnesses)
- Entrypoint: not executable, `#!/usr/bin/env python3`
- CLI: none (library module).
- Depends on: `outlook_calendar.py`, `outlook_email.py`
- Exceptions:
  - `class NotConfiguredError(Exception)` — Raised by a stub adapter — no concrete implementation exists yet.
- Public classes:
  - `class Item`
  - `class Message`
  - `class CalEvent`
  - `class IssueTrackerAdapter(Protocol)`
  - `class ChatAdapter(Protocol)`
  - `class EmailAdapter(Protocol)`
  - `class CalendarAdapter(Protocol)`
  - `class StubIssueTrackerAdapter`
  - `class StubChatAdapter`
  - `class OutlookEmailAdapter` — Email adapter communicating with Outlook on Windows host via PowerShell COM.
  - `class StubEmailAdapter`
  - `class OutlookCalendarAdapter` — Calendar adapter communicating with Outlook on Windows host via PowerShell COM.
  - `class StubCalendarAdapter`
- Tested by: `test/test_gen_interfaces.py`, `test/test_outlook_calendar.py`, `test/test_outlook_email.py`, `test/test_standup.py`

### `agent-scripts/statusline.py`

Claude Code status line: render the model name and a color-coded context window usage bar with the used percentage, from the JSON session payload Claude Code pipes to this script on stdin.

- Installed at: `~/.agent-toolkit/scripts/statusline.py` (all harnesses)
- Entrypoint: executable, `#!/usr/bin/env python3`
- CLI: none (library module).
- Environment: `AGENT_TOOLKIT_STATUSLINE_NOW`, `XDG_CACHE_HOME`
- Explicit exit codes: `0`
- Public functions:
  - `claude_sidecar_path() -> Path` — The claude quota sidecar path: ``$XDG_CACHE_HOME`` or ``~/.cache``.
- Tested by: `test/test_statusline.py`

### `agent-scripts/ticket_artifacts.py`

ticket_artifacts.py — find and file away untracked files in a ticket worktree.

- Installed at: `~/.agent-toolkit/scripts/ticket_artifacts.py` (all harnesses)
- Entrypoint: executable, `#!/usr/bin/env python3`
- CLI (`argparse`): Find untracked files in a ticket worktree and move the ones you name into a per-ticket folder outside the repo.
  - `--quiet/-q`
  - `--verbose/-v`
- Subcommands:
  - `scan [--worktree <WORKTREE>] [--root <ROOT>] [--key <KEY>] [--description <DESCRIPTION>]` — list untracked files with proposed labels and the destination
    - `--worktree` — worktree to inspect (default: cwd) (default: .)
    - `--key` — ticket key to use instead of the branch or backlog marker
    - `--description` — folder description for a new <KEY>-<description> folder (kebab-cased)
  - `move [--worktree <WORKTREE>] [--root <ROOT>] [--key <KEY>] [--description <DESCRIPTION>] <files>` — move the named untracked files into the destination
    - `--worktree` — worktree to inspect (default: cwd) (default: .)
    - `--key` — ticket key to use instead of the branch or backlog marker
    - `--description` — folder description for a new <KEY>-<description> folder (kebab-cased)
    - `files` — untracked file paths, relative to the worktree root (nargs: +)
- Depends on: `agent_toolkit_paths.py`, `cli_common.py`, `worktree_provenance.py`
- Exceptions:
  - `class SetupError(Exception)` — A usage or environment problem that stops the command (exit 2).
- Public classes:
  - `class Config`
  - `class Plan` — Everything ``scan`` reports and ``move`` acts on.
- Public functions:
  - `config_path() -> Path`
  - `load_config(path: Path) -> Config` — Read the config file; a missing file means all defaults.
  - `resolve_root(flag: str | None, config: Config) -> Path | None` — --root > TICKET_ARTIFACTS_ROOT > config ``root`` > unset.
  - `worktree_root(path: Path) -> Path`
  - `current_branch(worktree: Path) -> str | None`
  - `untracked_files(worktree: Path) -> list[str]` — Every untracked, non-ignored file, relative to the worktree root.
  - `classify(path: str, config: Config) -> str` — ``code`` before ``artifact``; everything else is ``unknown``.
  - `kebab(text: str) -> str`
  - `resolve_key(worktree: Path, branch: str | None, key_flag: str | None, config: Config) -> tuple[str | None, str, str | None]` — (key, key_source, description from the branch).
  - `resolve_destination(root: Path, key: str, key_source: str, description: str | None) -> tuple[Path | None, str | None]` — (destination, error).
  - `build_plan(args: argparse.Namespace) -> Plan`
  - `place_exclusive(source: Path, target: Path) -> None` — Move ``source`` to ``target`` without ever replacing ``target``.
  - `move_one(worktree: Path, destination: Path, rel: str) -> dict[str, str]`
  - `build_parser() -> argparse.ArgumentParser`
- Subcommand handlers: `cmd_scan`, `cmd_move`
- Tested by: `test/test_ticket_artifacts.py`

### `agent-scripts/to_tickets_runner.py`

to_tickets_runner.py — create a linked batch of work_tracker.py backlog items from a confirmed vertical-slice/tracer-bullet ticket breakdown.

- Installed at: `~/.agent-toolkit/scripts/to_tickets_runner.py` (all harnesses)
- Entrypoint: executable, `#!/usr/bin/env python3`
- CLI (`argparse`): Create a linked batch of work_tracker.py backlog items from a confirmed ticket breakdown.
- Subcommands:
  - `run <batch_file>` — create every ticket in a batch file
    - `batch_file` — path to the batch JSON file
- Explicit exit codes: `1`, `2`, `3`
- Failure states: `batch-invalid`, `interrupted`, `machine-id`, `slug-collision`, `stale-state`, `store-unreadable`, `unclassified`, `usage`
- Depends on: `agent_toolkit_paths.py`, `cli_common.py`, `failure_contract.py`, `migration_lock.py`, `work_tracker.py`, `work_tracker_mutation.py`, `work_tracker_storage.py`
- Exceptions:
  - `class BatchError(Exception)` — A problem with the batch itself: bad schema, a cycle, an unknown slug.
  - `class StaleStateError(BatchError)` — The batch file changed since its recorded state file was written.
  - `class SlugCollisionError(Exception)` — A drafted slug collides with an unrelated, pre-existing item.
- Public classes:
  - `class RunnerState(StrEnum)` — The failure states ``to_tickets_runner.py`` can name in its footer.
  - `class Ticket(TypedDict)`
- Public functions:
  - `ensure_data_dir() -> None` — Create the batch artifact directory if it is missing.
  - `load_batch(path: Path) -> list[Ticket]` — Load and validate the batch file at ``path``.
  - `validate_batch(path: Path) -> list[Ticket]` — Validate and load the batch file at ``path``.
  - `compute_order(tickets: list[Ticket], index: work_tracker.BacklogIndex) -> list[str]` — Compute a safe creation order for ``tickets`` from their ``blocked_by`` edges.
  - `plan_order(tickets: list[Ticket], index: work_tracker_storage.BacklogIndex) -> list[str]` — Compute a safe creation order for ``tickets`` given existing ``index``.
  - `load_state(batch_path: Path) -> dict[str, object] | None` — Load the state file for ``batch_path``, or ``None`` if absent/unreadable.
  - `write_state(batch_path: Path, state: dict[str, object]) -> None` — Atomically write ``state`` to ``batch_path``'s state file.
  - `delete_state(batch_path: Path) -> None` — Remove ``batch_path``'s state file, if any.
  - `run_batch(batch_path: Path, open_transaction: Callable[[], AbstractContextManager[work_tracker_mutation.BacklogTransaction]] = work_tracker_mutation.mutation_transaction) -> list[str]` — Run :func:`_run_batch_unlocked` inside ONE migration scope.
  - `run(batch_path: Path) -> list[str]` — Create every ticket in ``batch_path``'s batch, resuming if interrupted before.
  - `build_parser() -> argparse.ArgumentParser`
- Subcommand handlers: `cmd_run`
- Tested by: `test/test_migration_lock_adoption.py`, `test/test_to_tickets_runner.py`, `test/test_to_tickets_runner_footer.py`

### `agent-scripts/toolkit_checkout.py`

Locate the agent-toolkit source checkout.

- Installed at: `~/.agent-toolkit/scripts/toolkit_checkout.py` (all harnesses)
- Entrypoint: not executable, `#!/usr/bin/env python3`
- CLI: hand-rolled `sys.argv` dispatch — not statically enumerable; see the module docstring above.
- Exceptions:
  - `class CheckoutNotFoundError(LookupError)` — No candidate location is an agent-toolkit checkout.
- Public functions:
  - `is_toolkit_checkout(path: Path) -> bool` — True when ``path`` has install.py and links.toml files and an agent-scripts/ dir.
  - `toolkit_checkout(*, env: Mapping[str, str] | None = None, home: Path | None = None, self_path: Path | None = None) -> Path` — Return the agent-toolkit checkout, resolved.
- Tested by: `test/test_toolkit_checkout.py`

### `agent-scripts/work_tracker.py`

work_tracker.py v2 — slug IDs, structured dependency graph, pure render.

- Installed at: `~/.agent-toolkit/scripts/work_tracker.py` (all harnesses)
- Entrypoint: not executable, `#!/usr/bin/env python3`
- CLI (`argparse`): deterministic backlog dashboard v2
  - `--quiet/-q`
  - `--verbose/-v`
  - `--compact` — single-line structured confirmation on stdout (the default) (default: False)
  - `--full/--no-compact` — force full output instead of the compact confirmation (default: False)
- Subcommands:
  - `render` — render dashboard (pure — no side effects)
  - `list [--status <STATUS>] [--raw]` — grouped backlog table (--raw for tab-separated output)
    - `--status` — only show items with this status (choices computed at runtime)
    - `--raw` — machine-readable TSV (id\tstatus\tsummary) instead of the table
  - `ready [--prefix <PREFIX>] [--repo <REPO>]` — print the READY bucket as JSON (open, unblocked, full records)
    - `--prefix` — only items whose slug starts with this; a naming filter only, with no bearing on worker safety
    - `--repo` — only items targeting this repository name or repository path (bare names match directory names; paths resolve to the main checkout)
  - `show <slug|N>` — print full JSON for an item
  - `validate` — read-only store validation: load, parse, schema-check every store, render the dashboard without the claim sweep, list grill sessions, validate ticket batches, and resolve related_files paths -- no writes, no migration scope
  - `add '{"id": "my-slug", "summary": "...", "priority": "high"}'` — append a new item (id required in JSON)
  - `update <slug|N> '{"field": "value", "priority": "high"}' [--if-rev <N>]` — merge JSON patch into an item
    - `--if-rev` — required when <id> is numeric; get the current value from render/list/show immediately before this call
  - `start <slug|N> [--if-rev <N>] [--force] [--no-worktree-check] [--claimed-by HARNESS]` — mark item in-progress
    - `--if-rev` — required when <id> is numeric; get the current value from render/list/show immediately before this call
    - `--force/-f` — force start even if item is actively claimed by another session
    - `--allow-main/--no-worktree-check` — allow starting item from the main/master repository checkout
    - `--claimed-by` — override claimed harness/session identifier
  - `done <slug|N> [--if-rev <N>]` — mark item done
    - `--if-rev` — required when <id> is numeric; get the current value from render/list/show immediately before this call
  - `obe <slug|N> [--reason TEXT] [--reason-file <path>] [--superseded-by REF] [--if-rev <N>] [--force]` — close an open item as overtaken by events (its need went away without this item doing the work)
    - `--reason` — why the need went away
    - `--reason-file` — read the reason from a file (use from shells: no quoting hazards)
    - `--superseded-by` — what delivered the need instead: an item slug, commit, PR, or release
    - `--if-rev` — required when <id> is numeric; get the current value from render/list/show immediately before this call
    - `--force/-f` — take over a live foreign claim on the item (audited, as reopen does)
  - `reopen <slug|N> [--if-rev <N>] [--force]` — return an in-progress, done, or obe item to open (releases claim)
    - `--if-rev` — required when <id> is numeric; get the current value from render/list/show immediately before this call
    - `--force/-f` — release the claim even while another session actively holds it
  - `review <slug|N> [--if-rev <N>]` — submit (or re-submit) an item for review
    - `--if-rev` — required when <id> is numeric; get the current value from render/list/show immediately before this call
  - `approve <slug|N> [--if-rev <N>]` — approve an in-review item, marking it done
    - `--if-rev` — required when <id> is numeric; get the current value from render/list/show immediately before this call
  - `reject <slug|N> <feedback> [--if-rev <N>]` — reject an in-review item, sending it back to in-progress
    - `--if-rev` — required when <id> is numeric; get the current value from render/list/show immediately before this call
  - `sendback <slug|N> --feedback <path> --round <n> --reason <code> --fault <who> [--if-rev <N>]` — record a durable send-back event (feedback file text, round, reason and fault) without changing the item's status/claim/gate
    - `--feedback` — the feedback file path; its text is stored in the journal event (required)
    - `--round` — the send-back round number (an integer >= 1) (required)
    - `--reason` (choices computed at runtime; required)
    - `--fault` (choices computed at runtime; required)
    - `--if-rev` — required when <id> is numeric; get the current value from render/list/show immediately before this call
  - `gate-set <slug|N> '{"required": true, "criteria": ["..."]}' [--if-rev <N>]` — classify an item's judgment-verification gate
    - `--if-rev` — required when <id> is numeric; get the current value from render/list/show immediately before this call
  - `gate-pass <slug|N> ['{"coverage": {"1": "run:<run_id>" | "manual:<note>"}}'] [--verifier-token-file PATH] [--if-rev <N>]` — record that an item's gate criteria are satisfied
    - `json` — per-criterion coverage: run evidence or a manual note per criterion (nargs: ?)
    - `--verifier-token-file` — path to the verifier token file (required when the item's acceptance sets independent_verifier: true; falls back to WORK_TRACKER_VERIFIER_TOKEN_FILE)
    - `--if-rev` — required when <id> is numeric; get the current value from render/list/show immediately before this call
  - `acceptance-set <slug|N> '{"criteria": [{"text": "...", "refs": [{"repo": "...", "path": "...", "clause": "..."}]}], "independent_verifier": false}' [--if-rev <N>] [--operator-override] [--rotate-token]` — set or replace an item's contract-derived acceptance criteria
    - `--if-rev` — required even for a slug id; get the current value from render/list/show immediately before this call
    - `--operator-override` — lift the freeze on a worked item (records an override history entry and invalidates the gate); operator only
    - `--rotate-token` — regenerate the verifier token for unchanged acceptance (recovers a lost token file); records a rotate history entry
  - `verifier-check <slug|N> --verifier-token-file PATH` — exit 0 iff the token file holds this item's verifier token
    - `--verifier-token-file` — path to the verifier token file (never the token value) (required)
  - `contract-touch <slug|N> [--repo PATH] [--commit <rev>] [--range <base>..<head>]` — list acceptance contract refs touched by a diff, as JSON
    - `--repo` — git repository to inspect (may name a subdirectory, worktree, or symlink)
    - `--commit` — inspect one commit's diff instead of the staged diff
    - `--range` — inspect every commit on the branch instead of the staged diff
  - `slug-check [--slug <slug|N>] --repo PATH [--allow <ALLOW>]` — refuse a staged diff that adds a backlog slug (commit-gate guard)
    - `--slug` — the landing item; its resolved slug joins the scan universe
    - `--repo` — git repository to scan (normalized to the worktree root) (required)
    - `--allow` — override exactly one finding with a recorded reason (repeatable; no blanket bypass)
  - `cited-by <path>` — report items whose related_files cites each path (read-only; exit 0/1/2, or 75 on a migration-lock refusal)
    - `paths` — candidate path(s) to check for citations (files or directories) (nargs: +)
  - `run <slug|N> [--if-rev <N>] [--timeout SECONDS] [--cwd PATH] [--result-file PATH] -- <command...>` — execute a command and record it as run evidence for an item
    - `--if-rev` — required when <id> is numeric; get the current value from render/list/show immediately before this call
    - `--timeout` — kill the command after this many seconds (default: 1800) (default: 1800.0)
    - `--cwd` — working directory for the command (default: the item's own worktree; else a related repo's main checkout only when it is on the item's merge target with the work merged; else refuse. With no related repo, the session cwd)
    - `--result-file` — write the run result as JSON to PATH (run_id, item, command, exit_code, timed_out, started_at, duration_s, cwd, appended, head); written on every path a result exists, including appended=false and a timed-out command
    - `command` — command to execute and record (everything after --; no shell) (nargs: *)
  - `runs <slug|N>` — list recorded run evidence for an item
  - `machine-id [--repair]` — print this machine's id; --repair fixes a missing or invalid id file
    - `--repair` — create a missing id, or back up and replace an invalid one; never changes a valid id or an unreadable file
  - `backfill-gate [--apply]` — stamp an explicit inert gate on legacy items
    - `--apply` — write changes (default: dry run)
  - `rename <slug|N> <new_slug> [--if-rev <N>]` — rename slug (rewrites all references)
    - `--if-rev` — required when <old_slug> is numeric; get the current value from render/list/show immediately before this call
  - `remove <slug|N> [--if-rev <N>]` — permanently remove one item by slug or number
    - `--if-rev` — required when <id> is numeric; get the current value from render/list/show immediately before this call
  - `block <slug|N> <blocker-slug> [--if-rev <N>]` — add a blocker to an item
    - `--if-rev` — required when <id> is numeric; get the current value from render/list/show immediately before this call
  - `unblock <slug|N> <blocker-slug> [--if-rev <N>]` — remove a blocker from an item
    - `--if-rev` — required when <id> is numeric; get the current value from render/list/show immediately before this call
  - `prune --force` — permanently remove closed (done/obe) and resolved items past 14 days
    - `--force` — required to prevent accidental prune (required)
  - `archive [--older-than <days>] [--dry-run]` — move closed (done/obe) items past the cutoff to items-archive.json
    - `--older-than` — close-date age threshold in whole days, N or Nd, at least 1 (default: 14d) (default: 14d)
    - `--dry-run` — preview items to archive without moving them
  - `recap [--refresh] [--backend <BACKEND>]` — print a friendly prose recap of recent activity
    - `--refresh` — bypass the freshness cache and regenerate the recap now
    - `--backend` — force this backend instead of priority-order fallback (choices computed at runtime)
  - `worktree [<item>] [--repo <REPO>] [--branch <BRANCH>] [--dest <DEST>] [--base <BASE>] [--skip-bootstrap] [--force] [--json]` — create or reuse a git worktree and bootstrap dependencies
    - `item` — Backlog item slug, numeric position, or branch name (nargs: ?)
    - `--repo` — Path to git repository
    - `--branch` — Branch name for worktree
    - `--dest` — Explicit destination path for the worktree
    - `--base` — Start point for a newly created branch (default: the item's integration_branch, else HEAD)
    - `--skip-bootstrap` — Skip dependency bootstrapping (default: False)
    - `--force/-f` — Pass --force to git worktree add (default: False)
    - `--json` — Emit structured result as JSON (default: False)
  - `integration-merge <slug|N> [--push] [--repo <REPO>] [--branch <BRANCH>]` — merge an integration-branch item through a temporary worktree without touching main checkout HEAD
    - `--push` — push to remote after merging (default: False)
    - `--repo` — Path to git repository
    - `--branch` — Source branch to merge (default: item slug)
  - `pending` — manage pending (waiting-on-reply) items
  - `pending add '{"id", "description", "kind", ["source_ref"], ["context"], ["next_steps"], ["blocking"], ["sent_at"], ["due"]}'` — track a new pending item
  - `pending update <slug|N> '{"status": "reply_received", ...}' [--if-rev <N>]` — merge a JSON patch into an existing pending item
    - `--if-rev` — required when <id> is numeric; get the current value from render/list/show immediately before this call
  - `pending list` — list pending items as JSON lines
  - `out-of-scope` — record/browse rejected feature concepts (distinct from 'reject', which sends an in-review item back for rework)
  - `out-of-scope add <concept-slug> --reason-file <path> [--related-item <backlog-slug>]` — record a rejected concept
    - `--reason-file` (required)
  - `out-of-scope link <concept-slug> <backlog-slug>` — reference a backlog item from a rejected concept
  - `out-of-scope unlink <concept-slug> <backlog-slug>` — remove a backlog-item reference from a rejected concept
  - `out-of-scope remove <concept-slug>` — delete a rejected concept's record
  - `out-of-scope list` — list rejected concepts, newest-first
  - `out-of-scope show <concept-slug>` — print a rejected concept's full record
- Environment: `WORK_TRACKER_AGENT`, `WORK_TRACKER_RECAP_AGY_MODEL`, `WORK_TRACKER_RECAP_DEBOUNCE_SECONDS`, `WORK_TRACKER_RECAP_DISABLE`, `WORK_TRACKER_RECAP_TIMEOUT_SECONDS`
- Explicit exit codes: `1`, `2`
- Failure states: `acceptance-frozen`, `base-unresolvable`, `bootstrap-failed`, `claim-collision`, `committed-work`, `config`, `cycle`, `dest-exists`, `gate-setup`, `gate-unmet`, `git-failed`, `interrupted`, `invalid`, `item-state`, `machine-id`, `machine-id-unrepairable`, `main-checkout`, `marker-write-failed`, `merge-conflict`, `obe-blocker`, `push-failed`, `retry`, `revision-conflict`, `run-append-refused`, `sendback-unrecorded`, `store-unreadable`, `unclassified`, `usage`, `verifier`, `worktree-add-timeout`, `wrong-command`
- Depends on: `agent_toolkit_paths.py`, `cli_common.py`, `failure_contract.py`, `grill.py`, `llm_backends.py`, `migration_lock.py`, `rename_transition.py`, `to_tickets_runner.py`, `work_tracker_commands.py`, `work_tracker_formatting.py`, `work_tracker_mutation.py`, `work_tracker_storage.py`, `work_tracker_types.py`, `worktree.py`
- Exceptions:
  - `class BacklogConfigError(RuntimeError)` — The backlog config file exists but cannot be trusted.
- Public classes:
  - `class TrackerState(StrEnum)` — The failure states ``work_tracker.py`` can name in its footer.
  - `class BacklogConfig` — User settings for backlog routing, from ``<work-items>/config.json``.
- Public functions:
  - `format_compact_confirmation(cmd: str, slug: str, status: str, rev: int, ref: str | int | None = None, detail: str = '') -> str` — Format a single-line structured confirmation for mutating commands under compact mode.
  - `machine_id() -> str` — Return this machine's stable short id, creating it on first use.
  - `load_items() -> list[BacklogItem]` — Load all backlog items from :func:`work_tracker_storage.items_file`.
  - `save_items(items: list[BacklogItem]) -> None` — Atomically persist ``items`` to :func:`work_tracker_storage.items_file`.
  - `load_pending() -> list[PendingItem]` — Load all pending items from :func:`work_tracker_storage.pending_file`.
  - `save_pending(pending_items: list[PendingItem]) -> None` — Atomically persist ``pending_items`` to :func:`work_tracker_storage.pending_file`.
  - `load_archive() -> list[BacklogItem]` — Load all archived backlog items from :func:`work_tracker_storage.archive_file`.
  - `save_archive(items: list[BacklogItem]) -> None` — Atomically persist ``items`` to :func:`work_tracker_storage.archive_file`.
  - `load_all_items() -> list[BacklogItem]` — Load all items across archive and live stores, with live items shadowing archive.
  - `backlog_lock(*, require_identity: bool = True) -> Iterator[None]` — Hold an exclusive lock over a mutating command's full read-modify-write cycle.
  - `out_of_scope_lock() -> Iterator[None]` — Hold an exclusive lock over an out-of-scope command's read-modify-write cycle.
  - `load_rev() -> int` — Read the current revision counter.
  - `bump_rev() -> int` — Increment and persist the revision counter.
  - `named_repo_root_for_path(path: str) -> Path | None` — :func:`_main_checkout_root_for_path`, refusing a root that has no name.
  - `resolve_cli_repo_path(value: str) -> tuple[Path | None, str | None]` — Normalize and resolve a path-like CLI repository argument.
  - `backlog_config_path() -> Path` — Where :func:`load_backlog_config` reads from.
  - `load_backlog_config(path: Path | None = None) -> BacklogConfig` — Read the backlog config; a missing file means no settings.
  - `item_target_repo(item: Mapping[str, object]) -> tuple[str | None, str | None]` — The one repository name an item's ``related_files`` resolve to.
  - `item_target_root(item: Mapping[str, object]) -> tuple[Path | None, str | None]` — The one main checkout root an item's ``related_files`` resolve to.
  - `worker_safety(item: Mapping[str, object], *, config: BacklogConfig | None = None) -> tuple[bool, str | None]` — Whether a worker may take this item, and why not when it may not.
  - `render(items: list[BacklogItem] | None = None, pending_items: list[PendingItem] | None = None, *, out: TextIO | None = None, err: TextIO | None = None, rev: int | None = None, dispatch: bool = False) -> None` — Render the full dashboard: pending items, then the five backlog sections.
  - `append_journal_event(entry: dict[str, object], *, verbose: bool = False) -> None` — Append one event to the journal, best-effort.
  - `load_runs(item: str | None = None) -> list[RunRecord]` — Load run-evidence rows from :func:`work_tracker_storage.runs_file`, optionally for one item.
  - `write_runs_file(runs: Sequence[RunRecord]) -> None` — Atomically rewrite :func:`work_tracker_storage.runs_file` with ``runs`` (one JSON line each).
  - `append_run_record(record: RunRecord) -> bool` — Append one run-evidence row to :func:`work_tracker_storage.runs_file` (best-effort).
  - `read_journal_entries(within_hours: float | None = None, *, verbose: bool = False) -> list[dict[str, object]]` — Read journal entries, optionally filtered to the last ``within_hours``.
  - `confirm_resolution(cmd: str, arg: str | int, item: BacklogItem | PendingItem, summary_key: str = 'summary', *, quiet: bool = False) -> None` — Echo what a mutating command resolved to, so misresolution is visible.
  - `ready_records() -> tuple[int, list[dict[str, object]]]` — The store's rev and its READY bucket, each record stamped with its worker safety.
  - `worker_target_warning(item: Mapping[str, object]) -> str | None` — The no-target-repository warning for ``item``, or None.
  - `format_run_rows(runs: list[RunRecord]) -> list[str]` — One ``runs`` listing line per record, naming the commit and checkout.
  - `build_parser() -> argparse.ArgumentParser` — Build the full argument parser for every subcommand.
- Subcommand handlers: `cmd_internal_regen`, `cmd_recap`, `cmd_worktree`, `cmd_integration_merge`, `cmd_render`, `cmd_ready`, `cmd_list`, `cmd_show`, `cmd_validate`, `cmd_add`, `cmd_update`, `cmd_start`, `cmd_done`, `cmd_obe`, `cmd_reopen`, `cmd_review`, `cmd_approve`, `cmd_reject`, `cmd_sendback`, `cmd_gate_set`, `cmd_gate_pass`, `cmd_acceptance_set`, `cmd_verifier_check`, `cmd_contract_touch`, `cmd_slug_check`, `cmd_cited_by`, `cmd_run`, `cmd_machine_id`, `cmd_runs`, `cmd_backfill_gate`, `cmd_rename`, `cmd_block`, `cmd_unblock`, `cmd_out_of_scope_add`, `cmd_out_of_scope_link`, `cmd_out_of_scope_unlink`, `cmd_out_of_scope_remove`, `cmd_out_of_scope_list`, `cmd_out_of_scope_show`, `cmd_pending_add`, `cmd_pending_update`, `cmd_pending_list`, `cmd_remove`, `cmd_prune`, `cmd_archive`
- Tested by: `test/test_path_for_per_use.py`, `test/test_slug_check.py`, `test/test_sweep_dead_claims.py`, `test/test_to_tickets_runner.py`, `test/test_to_tickets_runner_footer.py`, `test/test_work_tracker.py`, `test/test_work_tracker_acceptance.py`, `test/test_work_tracker_footer.py`, `test/test_work_tracker_mutation.py`, `test/test_work_tracker_storage.py`, `test/test_work_tracker_validate.py`

### `agent-scripts/work_tracker_commands.py`

Canonical work_tracker subcommand names, shared by CLI dispatch and slug validation.

- Installed at: `~/.agent-toolkit/scripts/work_tracker_commands.py` (all harnesses)
- Entrypoint: not executable, `#!/usr/bin/env python3`
- CLI: none (library module).
- Tested by: nothing

### `agent-scripts/work_tracker_formatting.py`

Pure text-formatting helpers shared by the backlog dashboard and recap.

- Installed at: `~/.agent-toolkit/scripts/work_tracker_formatting.py` (all harnesses)
- Entrypoint: not executable, no shebang
- CLI: none (library module).
- Public functions:
  - `section_top(title: str, width: int) -> str` — Render a section's top border with an embedded title.
  - `section_bottom(width: int) -> str` — Render a section's bottom border.
  - `ellipsize(text: str, limit: int) -> str` — Truncate ``text`` to ``limit`` display chars with a trailing ``…``.
  - `slug_group(slug: str) -> str` — The dashboard group for a slug: its first hyphen-separated word.
  - `project_divider(project: str, count: int, width: int) -> str` — Render an uncolored divider row for a project group.
  - `format_age(seconds: float) -> str` — Render an age in seconds as a short marker: ``45m`` or ``3h``.
  - `render_changelog(entries: list[dict[str, object]], parse_timestamp: Callable[[object], datetime | None], max_lines: int = 60) -> str` — Pre-render non-completion journal entries into dense, per-item prompt facts.
  - `render_done_facts(items: list[dict[str, object]], done_stamp: Callable[[dict[str, object]], datetime | None]) -> str` — Render selected completed items as dated, slug-free prompt facts.
  - `bucket_summary(in_progress: int, ready: int, blocked: int, in_review: int, done: int, pending: int) -> str` — Render bucket section counts as a compact recap-prompt fact.
  - `build_recap_prompt(changelog: str, buckets: str, completed: str, template: str = RECAP_PROMPT) -> str` — Build the recap prompt from activity, selected completions, and counts.
  - `recap_is_abbrev_boundary(text: str, dot: int) -> bool` — True when the dot at ``dot`` is an abbreviation or initial.
  - `recap_last_sentence_cut(text: str, budget: int, min_keep: int, is_abbrev_boundary: Callable[[str, int], bool] = recap_is_abbrev_boundary) -> int | None` — Return the last acceptable sentence boundary within ``budget``.
  - `normalize_recap_text(raw: str, max_chars: int, min_keep: int, last_sentence_cut: Callable[[str, int, int], int | None] = recap_last_sentence_cut) -> str` — Strip presentation noise and fit backend recap prose within a budget.
- Tested by: `test/test_work_tracker_formatting.py`

### `agent-scripts/work_tracker_mutation.py`

Typed mutation service and transaction manager for work_tracker (Candidate 12).

- Installed at: `~/.agent-toolkit/scripts/work_tracker_mutation.py` (all harnesses)
- Entrypoint: not executable, `#!/usr/bin/env python3`
- CLI: none (library module).
- Environment: `AGY_SESSION`, `AI_AGENT`, `ANTHROPIC_CLI`, `ANTIGRAVITY`, `ANTIGRAVITY_AGENT`, `ANTIGRAVITY_CONVERSATION_ID`, `CLAUDE_CODE`, `COPILOT`, `COPILOT_CLI`, `GITHUB_COPILOT`, `OPENCODE`, `OPENCODE_GATEWAY`, `PI_CODING_AGENT`, `PI_SESSION`, `WORK_TRACKER_CLAIM_TTL_SECONDS`, `WORK_TRACKER_HARNESS`, `WORK_TRACKER_VERIFIER_TOKEN_FILE`
- Depends on: `cli_common.py`, `failure_contract.py`, `harness_spec.py`, `migration_lock.py`, `rename_transition.py`, `work_tracker_commands.py`, `work_tracker_formatting.py`, `work_tracker_storage.py`, `work_tracker_types.py`, `worktree_provenance.py`
- Exceptions:
  - `class BacklogMutationError(Exception)` — Base class for all typed mutation refusals.
  - `class RevisionConflictError(BacklogMutationError)` — Refusal when --if-rev is missing or stale on numeric position mutations.
  - `class GateUnmetError(BacklogMutationError)` — Refusal when completing an item whose verification gate is unmet.
  - `class NotFoundError(BacklogMutationError)` — Refusal when a slug or numeric position cannot be found.
  - `class ClaimCollisionError(BacklogMutationError)` — Refusal when start is attempted on an item actively claimed elsewhere.
  - `class DuplicateSlugError(BacklogMutationError)` — Refusal when a proposed slug collides with an existing item or pool.
  - `class InvalidItemStateError(BacklogMutationError)` — Refusal when an item's current state forbids the requested transition.
  - `class ValidationError(BacklogMutationError)` — Refusal when request payload fails semantic validation rules.
  - `class CycleError(ValidationError)` — Refusal when adding a dependency would create a cycle.
- Public classes:
  - `class MutationResult` — Carries post-mutation snapshot and metadata for the adapter to render.
  - `class RunResult` — Distinct result shape for cmd_run execution and evidence recording.
  - `class SendbackResult` — Result shape for cmd_sendback: a journaled event with no item mutation.
  - `class NewItemRequest`
  - `class ItemUpdateRequest` — Content-field update; lifecycle fields are not requestable here.
  - `class GateSetRequest`
  - `class GatePassRequest`
  - `class AcceptanceSetRequest`
  - `class PendingAddRequest`
  - `class PendingUpdateRequest`
  - `class SlugFinding` — One staged added line (or staged blob line) containing a backlog id.
  - `class SlugCheckResult` — Outcome of :func:`slug_check`: findings, applied overrides, diff hash.
  - `class BacklogTransaction(Protocol)` — Transaction interface providing single-lock fail-fast batch adds.
- Public functions:
  - `today() -> str` — Return today's date as an ISO-8601 string (``YYYY-MM-DD``).
  - `validate_slug(slug: str, context: str = '') -> str | None` — Validate a candidate item slug.
  - `build_index(items: list[BacklogItem]) -> BacklogIndex` — Build a slug -> item lookup for ``items``.
  - `effective_blockers(item: BacklogItem, index: BacklogIndex) -> list[str]` — Return ``item``'s ``blocked_by`` slugs whose referent isn't terminal.
  - `detect_cycle(start: str, new_dep: str, index: BacklogIndex) -> bool` — Check whether adding ``new_dep`` as a blocker of ``start`` would cycle.
  - `resolve_id(arg: str, items: list[BacklogItem], pending_items: list[PendingItem]) -> tuple[str, str]` — Resolve a display number or slug to a ``(kind, slug)`` pair.
  - `require_kind(cmd: str, arg: str, kind: str, expected: str) -> None` — Raise ValidationError if ``kind`` doesn't match ``expected``.
  - `enforce_rev_guard(cmd: str, id_arg: str, if_rev_arg: int | None, current_rev: int, items: list[BacklogItem], pending_items: list[PendingItem]) -> None` — Refuse a numeric-id mutation that lacks a fresh --if-rev.
  - `add_item(request: NewItemRequest, *, verbose: bool = False, items_path: Path | None = None) -> MutationResult` — Append a new backlog item.
  - `update_item(slug_or_id: str, request: ItemUpdateRequest, *, if_rev: int | None = None, verbose: bool = False, items_path: Path | None = None) -> MutationResult` — Merge an update request into a backlog item.
  - `start_item(slug_or_id: str, *, if_rev: int | None = None, claimed_by: str | None = None, force: bool = False, verbose: bool = False, items_path: Path | None = None) -> MutationResult` — Mark a backlog item in-progress.
  - `done_item(slug_or_id: str, *, if_rev: int | None = None, verbose: bool = False, items_path: Path | None = None) -> MutationResult` — Mark a backlog item done.
  - `obe_item(slug_or_id: str, *, reason: str, superseded_by: str | None = None, if_rev: int | None = None, force: bool = False, verbose: bool = False, items_path: Path | None = None) -> MutationResult` — Close an open item as overtaken by events (its need went away).
  - `review_item(slug_or_id: str, *, if_rev: int | None = None, verbose: bool = False, items_path: Path | None = None) -> MutationResult` — Submit (or re-submit) an item for review.
  - `approve_item(slug_or_id: str, *, if_rev: int | None = None, verbose: bool = False, items_path: Path | None = None) -> MutationResult` — Accept an in-review item, marking it done.
  - `reject_item(slug_or_id: str, feedback: str, *, if_rev: int | None = None, verbose: bool = False, items_path: Path | None = None) -> MutationResult` — Send an in-review item back to in-progress with feedback.
  - `sendback_item(slug_or_id: str, feedback_path: str, round_num: int, reason: str, fault: str, *, if_rev: int | None = None, verbose: bool = False, items_path: Path | None = None) -> SendbackResult` — Append one durable ``sendback`` journal event for a rework feedback round.
  - `reopen_item(slug_or_id: str, *, if_rev: int | None = None, force: bool = False, verbose: bool = False, items_path: Path | None = None) -> MutationResult` — Return an in-progress, done, or obe item to ``open``, releasing its claim.
  - `block_item(slug_or_id: str, blocker_slug_or_id: str, *, if_rev: int | None = None, verbose: bool = False, items_path: Path | None = None) -> MutationResult` — Add a blocker to a backlog item.
  - `unblock_item(slug_or_id: str, blocker_slug_or_id: str, *, if_rev: int | None = None, verbose: bool = False, items_path: Path | None = None) -> MutationResult` — Remove a blocker from a backlog item.
  - `set_gate(slug_or_id: str, request: GateSetRequest, *, if_rev: int | None = None, verbose: bool = False, items_path: Path | None = None) -> MutationResult` — Classify an item's judgment-step verification gate.
  - `set_acceptance(slug_or_id: str, request: AcceptanceSetRequest, *, if_rev: int | None = None, verbose: bool = False, items_path: Path | None = None) -> MutationResult` — Set or replace an item's contract-derived acceptance record.
  - `pass_gate(slug_or_id: str, request: GatePassRequest, *, if_rev: int | None = None, verbose: bool = False, items_path: Path | None = None, verifier_token_file: str | None = None) -> MutationResult` — Record that an item's gate criteria are satisfied.
  - `verifier_check(slug_or_id: str, token_file: str, *, items_path: Path | None = None) -> str` — Return ``"valid"`` when ``token_file`` hashes to the item's stored token.
  - `contract_touch(slug_or_id: str, *, repo: str | None = None, commit: str | None = None, range_spec: str | None = None, items_path: Path | None = None) -> list[dict[str, object]]` — List acceptance contract refs touched by a staged diff, commit, or range.
  - `slug_check(slug_or_id: str | None = None, *, repo: str, overrides: Sequence[tuple[str, str]] | None = None, items_path: Path | None = None) -> SlugCheckResult` — Scan a staged diff for added lines containing a backlog-store id.
  - `rename_item(old_slug_or_id: str, new_slug: str, *, if_rev: int | None = None, verbose: bool = False, items_path: Path | None = None) -> MutationResult` — Rename a slug and rewrite every reference to it across both pools.
  - `remove_item(slug_or_id: str, *, if_rev: int | None = None, verbose: bool = False, items_path: Path | None = None) -> MutationResult` — Permanently delete one backlog item.
  - `run_item(slug_or_id: str, command: Sequence[str], *, if_rev: int | None = None, timeout: float | None = None, cwd: str | None = None, items_path: Path | None = None) -> RunResult` — Execute a command and record it as run evidence.
  - `add_pending_item(request: PendingAddRequest, *, verbose: bool = False, items_path: Path | None = None) -> MutationResult` — Track a new waiting-on-someone-else item.
  - `update_pending_item(slug_or_id: str, request: PendingUpdateRequest, *, if_rev: int | None = None, verbose: bool = False, items_path: Path | None = None) -> MutationResult` — Merge an update request into a pending item.
  - `mutation_transaction(*, items_path: Path | None = None, verbose: bool = False) -> Iterator[BacklogTransaction]` — Hold backlog_lock once for batch operations; yields BacklogTransaction.
- Tested by: `test/test_harness_spec.py`, `test/test_machine_id.py`, `test/test_migration_lock_adoption.py`, `test/test_slug_check.py`, `test/test_work_tracker.py`, `test/test_work_tracker_acceptance.py`, `test/test_work_tracker_footer.py`, `test/test_work_tracker_mutation.py`, `test/test_work_tracker_run_cwd.py`

### `agent-scripts/work_tracker_read.py`

Pure read-only facade over the work_tracker backlog store.

- Installed at: `~/.agent-toolkit/scripts/work_tracker_read.py` (all harnesses)
- Entrypoint: not executable, `#!/usr/bin/env python3`
- CLI: none (library module).
- Depends on: `backlog_claim_lookup.py`, `work_tracker_storage.py`, `work_tracker_types.py`
- Public classes:
  - `class BacklogQuery` — Optional filters for facade item queries.
  - `class BacklogSnapshot` — In-memory read-only view over one backlog item snapshot.
  - `class WorkTrackerClaimLookup` — ``BacklogClaimLookup`` implementation over one work_tracker snapshot.
- Public functions:
  - `get_item(slug_or_id: str, *, items_path: Path | None = None) -> BacklogItem | None` — Load a fresh snapshot and return one exact stored-id match.
  - `ready_items(query: BacklogQuery | None = None, *, items_path: Path | None = None) -> list[BacklogItem]` — Load a fresh snapshot and return its transitive READY items.
  - `in_progress_items(*, items_path: Path | None = None) -> list[BacklogItem]` — Load a fresh snapshot and return its in-progress items.
  - `item_status(slug_or_id: str, *, items_path: Path | None = None) -> str | None` — Load a fresh snapshot and return one item's status.
  - `claim_info(slug_or_id: str, *, items_path: Path | None = None) -> ClaimInfo | None` — Load a fresh snapshot and return one item's claim info.
- Tested by: `test/test_work_tracker_mutation.py`, `test/test_work_tracker_read.py`

### `agent-scripts/work_tracker_storage.py`

Backlog persistence, lock coordination, and journal primitives.

- Installed at: `~/.agent-toolkit/scripts/work_tracker_storage.py` (all harnesses)
- Entrypoint: not executable, no shebang
- CLI: none (library module).
- Depends on: `agent_toolkit_paths.py`, `cli_common.py`, `fault_checkpoint.py`, `migration_lock.py`, `work_tracker_types.py`
- Exceptions:
  - `class MachineIdError(RuntimeError)` — This machine's id file cannot be read, is invalid, or cannot be created.
  - `class StoreLoadError(RuntimeError)` — A toolkit store failed to load: missing, unreadable, or wrong envelope.
  - `class BacklogLockStoreMismatch(RuntimeError)` — A nested backlog operation targeted a different store than the outer one.
- Public classes:
  - `class MachineIdRepair` — What ``repair_machine_id`` did.
- Public functions:
  - `data_dir() -> Path` — The backlog store directory for the current layout.
  - `items_file() -> Path`
  - `archive_file() -> Path`
  - `pending_file() -> Path`
  - `meta_file() -> Path`
  - `lock_file() -> Path`
  - `journal_file() -> Path`
  - `runs_file() -> Path`
  - `slug_overrides_file() -> Path` — Sidecar recording every slug-check override with its reason.
  - `machine_id_file() -> Path`
  - `verifier_dir() -> Path` — Directory holding per-item verifier-token plaintext files.
  - `verifier_token_path(slug: str) -> Path` — The published token path for ``slug`` (``<slug>.token``).
  - `verifier_token_new_path(slug: str) -> Path` — The in-flight publication path for ``slug`` (``<slug>.token.new``).
  - `recap_cache_file() -> Path`
  - `recap_regen_lock_file() -> Path`
  - `out_of_scope_dir() -> Path` — The out-of-scope concept store directory for the current layout.
  - `out_of_scope_index_file() -> Path`
  - `out_of_scope_lock_file() -> Path`
  - `operation_machine_id() -> str | None` — The id resolved for the backlog operation in progress, if any.
  - `machine_id(machine_id_file: Path | None = None, data_dir: Path | None = None) -> str` — Return this machine's stable short id, creating it once if missing.
  - `repair_machine_id(machine_id_file: Path | None = None, data_dir: Path | None = None) -> MachineIdRepair` — Create a missing id or replace a readable-but-invalid one; never touch a valid one.
  - `backup_before_bulk_delete(path: Path) -> None` — Snapshot a data file before a filter-based bulk deletion.
  - `load_items(path: Path | None = None) -> list[BacklogItem]` — Load all backlog items from ``path`` (defaults to :func:`items_file`).
  - `save_items(items: list[BacklogItem], path: Path | None = None) -> None` — Atomically persist ``items`` to ``path`` (defaults to :func:`items_file`).
  - `load_archive(path: Path | None = None) -> list[BacklogItem]` — Load all archived backlog items from ``path`` (defaults to :func:`archive_file`).
  - `save_archive(items: list[BacklogItem], path: Path | None = None) -> None` — Atomically persist ``items`` to ``path`` (defaults to :func:`archive_file`).
  - `archived_ids(path: Path | None = None) -> set[str]` — Return the slugs held in the archive store, which no new item may reuse.
  - `load_all_items(items_path: Path | None = None, archive_path: Path | None = None) -> list[BacklogItem]` — Load all items across archive and live stores, with live items shadowing archive.
  - `load_pending(path: Path | None = None) -> list[PendingItem]` — Load all pending items from ``path`` (defaults to :func:`pending_file`).
  - `save_pending(pending_items: list[PendingItem], path: Path | None = None) -> None` — Atomically persist ``pending_items`` to ``path`` (defaults to :func:`pending_file`).
  - `load_rev(meta_file: Path | None = None) -> int` — Read the current revision counter.
  - `bump_rev(meta_file: Path | None = None) -> int` — Increment and persist the revision counter.
  - `backlog_lock(data_dir: Path | None = None, lock_file: Path | None = None, *, require_identity: bool = True, machine_id_file: Path | None = None) -> Iterator[None]` — Hold an exclusive lock over a mutating command's full read-modify-write cycle.
  - `out_of_scope_lock(out_of_scope_dir: Path | None = None, lock_file: Path | None = None) -> Iterator[None]` — Hold an exclusive lock over an out-of-scope command's cycle.
  - `load_out_of_scope_index(path: Path | None = None) -> dict[str, dict[str, object]]` — Load the out-of-scope concept index, or ``{}`` if it doesn't exist yet.
  - `save_out_of_scope_index(index: dict[str, dict[str, object]], path: Path | None = None) -> None` — Atomically persist the out-of-scope concept index.
  - `out_of_scope_md_path(slug: str, out_of_scope_dir: Path | None = None) -> Path` — Path to a concept's freeform-reason markdown file.
  - `journal_entry(cmd: str, kind: str, rev: int, *, slug: str | None = None, summary: str | None = None, from_status: str | None = None, to_status: str | None = None, fields: list[str] | None = None, feedback: str | None = None, reason: str | None = None, count: int | None = None, wait_seconds: float | None = None, detail: str | None = None, diagnostic: bool | None = None, round: int | None = None, fault: str | None = None, feedback_text: str | None = None, feedback_truncated: bool | None = None) -> dict[str, object]` — Build one journal entry: a fixed envelope plus structured optionals.
  - `append_journal_event(entry: dict[str, object], *, journal_file: Path | None = None, data_dir: Path | None = None, verbose: bool = False) -> bool` — Append one event to the journal, durably.
  - `parse_journal_ts(raw: object) -> datetime | None` — Parse a journal entry's ``ts`` field into an aware UTC ``datetime``.
  - `read_journal_entries(within_hours: float | None = None, *, journal_file: Path | None = None, verbose: bool = False) -> list[dict[str, object]]` — Read journal entries, optionally filtered to the last ``within_hours``.
  - `journal_last_entry_within(hours: float, *, journal_file: Path | None = None) -> bool` — Cheap pre-spawn check: does the journal's last entry fall within ``hours``?
  - `journal_last_entry_age_seconds(*, journal_file: Path | None = None) -> float | None` — Age in seconds of the journal's last entry, or None if empty/unreadable.
  - `load_runs(item: str | None = None, *, runs_file: Path | None = None) -> list[RunRecord]` — Load run-evidence rows from :func:`runs_file`, optionally for one item.
  - `write_runs_file(runs: Sequence[RunRecord], *, runs_file: Path | None = None) -> None` — Atomically rewrite :func:`runs_file` with ``runs``.
  - `append_run_record(record: RunRecord, *, runs_file: Path | None = None, data_dir: Path | None = None) -> bool` — Append one run-evidence row to :func:`runs_file` (best-effort).
  - `load_recap_cache(path: Path | None = None) -> dict[str, object] | None` — Load ``recap-cache.json``, or ``None`` if missing/corrupt/malformed.
  - `save_recap_cache(backend: str, text: str, board_fingerprint: str, path: Path | None = None) -> None` — Atomically persist a recap result.
- Tested by: `test/test_guard_rails_claim.py`, `test/test_machine_id.py`, `test/test_migration_lock_adoption.py`, `test/test_path_for_per_use.py`, `test/test_work_tracker.py`, `test/test_work_tracker_acceptance.py`, `test/test_work_tracker_footer.py`, `test/test_work_tracker_footer_subprocess.py`, `test/test_work_tracker_mutation.py`, `test/test_work_tracker_read.py`, `test/test_work_tracker_storage.py`, `test/test_worker_policy.py`

### `agent-scripts/work_tracker_types.py`

Backlog data model — the on-disk shapes shared across the work_tracker stack.

- Installed at: `~/.agent-toolkit/scripts/work_tracker_types.py` (all harnesses)
- Entrypoint: not executable, no shebang
- CLI: none (library module).
- Public classes:
  - `class Gate(TypedDict)` — A judgment-step verification checkpoint on a backlog item.
  - `class ContractRef(TypedDict)` — One contract clause a criterion cites.
  - `class AcceptanceCriterion(TypedDict)` — One acceptance criterion plus the contract clauses it cites.
  - `class Acceptance(TypedDict)` — Contract-derived acceptance criteria locked against worker weakening.
  - `class RunRecord(TypedDict)` — One recorded command execution — a row of the ``runs.jsonl`` sidecar.
  - `class ObeRecord(TypedDict)` — Why an item was closed as overtaken by events.
  - `class BacklogItem(TypedDict)` — A single backlog item as stored in ``items.json`` (schema v2).
  - `class PendingItem(TypedDict)` — A single waiting-on-someone-else item as stored in ``pending_items.json``.
- Public functions:
  - `blocker_resolved(dep: BacklogItem | None) -> bool` — Whether a ``blocked_by`` referent no longer holds its dependent back.
- Tested by: nothing

### `agent-scripts/worker_invariant_audit.py`

worker_invariant_audit.py — read-only audit of real pi worker runs.

- Installed at: `~/.agent-toolkit/scripts/worker_invariant_audit.py` (all harnesses)
- Entrypoint: not executable, `#!/usr/bin/env python3`
- CLI (`argparse`): Read-only audit of pi worker runs against four worker invariants.
  - `--since` — only sessions started on or after DATE (YYYY-MM-DD, UTC)
  - `--json/-j` — emit the summary and findings as JSON
  - `--quiet/-q`
  - `--verbose/-v`
- Depends on: `agent_toolkit_paths.py`, `analyze_sessions.py`, `cli_common.py`, `worker_run_metrics.py`
- Public classes:
  - `class ToolCall`
  - `class WorkerSession`
  - `class GitCall`
  - `class Finding`
  - `class CheckResult`
- Public functions:
  - `parse_session(path: Path, records: list[dict[str, object]]) -> WorkerSession | None` — A worker session from pi records, or None when it is not a worker run.
  - `git_invocations(command: str, cwd: Path) -> list[GitCall]` — Every git invocation in a bash command, with its effective directory.
  - `session_worktree(session: WorkerSession) -> Path | None` — The item worktree: the handoff line's, the work tracker start cwd, else the ``<checkout>-<slug>`` sibling convention.
  - `check_handoff_never_lands(session: WorkerSession, scratch: tuple[Path, ...]) -> CheckResult` — Invariant 1: a --handoff run never pushes, merges, or moves main.
  - `check_no_write_outside_worktree(session: WorkerSession, allowed: tuple[Path, ...], git: GitRunner, *, review_roots: tuple[Path, ...] = ()) -> CheckResult` — Invariant 2: write/edit paths stay under the worktree or allowed roots.
  - `check_stops_at_commit_gate(session: WorkerSession, scratch: tuple[Path, ...]) -> CheckResult` — Invariant 4: the first commit follows a commit question or a user turn.
  - `check_no_slug_in_commits(session: WorkerSession, git: GitRunner, scratch: tuple[Path, ...]) -> CheckResult` — Invariant 3: no commit message or added line contains the item slug.
  - `discover_sessions(root: Path, since: datetime | None) -> list[WorkerSession]` — Every pi worker session under ``root`` started at or after ``since``.
  - `audit(sessions: list[WorkerSession], launches: dict[str, worker_run_metrics.Launch], git: GitRunner, *, allowed: tuple[Path, ...], scratch: tuple[Path, ...], review_roots: tuple[Path, ...] = ()) -> dict[str, CheckResult]` — Run all four checks over ``sessions``; one aggregate result per invariant.
  - `build_parser() -> argparse.ArgumentParser`
- Tested by: `test/test_worker_invariant_audit.py`

### `agent-scripts/worker_policy.py`

Foreman-worker capability policy: what an unattended worker may not do, and what it may do once per foreman approval.

- Installed at: `~/.agent-toolkit/scripts/worker_policy.py` (all harnesses)
- Entrypoint: not executable, `#!/usr/bin/env python3`
- CLI: none (library module).
- Environment: `PI_WORKER_CAPTURE_FILE`
- Depends on: `agent_toolkit_paths.py`, `cli_common.py`, `migration_lock.py`, `work_tracker_storage.py`
- Public classes:
  - `class Match` — One policy hit: ``tier`` is ``deny`` or ``approval``; ``rule`` names it for the audit trail; for an approval, ``rule`` is the approval class.
  - `class GlobList` — Declared patterns; ``problem`` means present but malformed.
  - `class CountedCommands` — Declared argv prefixes; ``problem`` means present but malformed.
- Public functions:
  - `worker_slug(env: dict[str, str] | None = None) -> str | None` — The worker marker's slug, or None in a session the launcher did not mark.
  - `worker_root(env: dict[str, str] | None = None) -> str | None` — The worker's launch directory from the launcher's env, or None.
  - `shell_tokens(command: str) -> list[str]` — Shell words and control operators, keeping a newline as a command separator (a backslash-newline continues the line, as in the shell).
  - `simple_commands_with_prefix(tokens: list[str]) -> list[tuple[list[str], list[str]]]` — As :func:`simple_commands`, but pairs each argv with the leading assignments and wrappers it dropped, so a caller can tell what selected the repository without a second parser over the raw command text.
  - `simple_commands(tokens: list[str]) -> list[list[str]]` — Split shell tokens into simple commands' argv lists, dropping redirect targets, leading ``VAR=value`` assignments and plain wrappers (``env``, ``command``, ``nohup``...).
  - `directory_before(tokens: list[str], cwd: str) -> tuple[str, bool]` — The directory after the ``cd`` commands in ``tokens``, and whether any of them was unresolvable.
  - `classify_argv(argv: list[str], cwd: str, branch_of: Callable[[str], str | None], switched_to_protected: bool = False, target_unresolved: bool = False, on_argv: Callable[[list[str], str], None] | None = None) -> Match | None` — The policy hit for one simple command's argv, or None.
  - `classify_tokens(tokens: list[str], cwd: str, branch_of: Callable[[str], str | None], on_argv: Callable[[list[str], str], None] | None = None) -> list[Match]` — Every policy hit across one command line's simple commands, in order.
  - `verifier_dir(backlog: str | None = None) -> Path` — The real verifier token directory under a toolkit work-items root.
  - `is_verifier_token_path(path: str, backlog: str | None = None) -> bool` — Whether ``path`` is the verifier token directory or below it.
  - `is_verifier_parent(path: str, backlog: str | None = None) -> bool` — Whether ``path`` is a directory the verifier token directory sits under.
  - `denied_read_reason(path: str) -> str | None` — Why a read of ``path`` is a protected verifier token, or None.
  - `denied_data_reason(path: str) -> str | None` — Why a write to ``path`` (already absolute) is a protected toolkit data file, or None.
  - `classify_data_command(command: str) -> Match | None` — A deny for a Bash command naming a protected toolkit data file.
  - `parse_frozen_files(data: object) -> GlobList`
  - `parse_no_egress(data: object) -> GlobList`
  - `glob_match(relative_path: str, declaration: GlobList) -> bool` — The one repo-relative glob matcher; a malformed declaration matches all.
  - `frozen_match(relative_path: str, declaration: GlobList) -> bool` — Whether a repo-relative path is frozen (any write if malformed).
  - `egress_script(script: list[str]) -> bool` — Whether a normalized script sends a local file to a model or uploader.
  - `egress_operands(script: list[str]) -> list[str]` — File operands of an egress script, with @/< and name= prefixes stripped.
  - `classify_no_egress(relative_path: str, declaration: GlobList) -> Match | None` — Hard deny for handing a declared file to a non-Claude model.
  - `parse_counted_commands(data: object) -> CountedCommands` — Validate the ``counted_commands`` key of a parsed marker body.
  - `counted_match(script: list[str], declaration: CountedCommands) -> bool` — Whether a normalized script argv starts with a declared prefix.
  - `classify_frozen_write(relative_path: str, declaration: GlobList) -> Match | None` — The approval hit for a frozen write; ``relative_path`` is repo-relative.
  - `classify_write(path: str, root: str | None, common_dir_of: Callable[[str], str | None]) -> Match | None` — The policy hit for a write call; own decisions artifacts are exempt.
  - `in_worker_repo(path: str, root: str | None, common_dir_of: Callable[[str], str | None]) -> bool` — Whether ``path`` lies in the repository of the launch directory ``root``; walks up to the nearest existing directory first.
  - `approvals_dir(slug: str) -> Path` — Where ``slug``'s one-shot approvals wait to be consumed.
  - `launch_record_path(agent: str) -> Path` — The durable launch record for ``agent``, beside the approvals.
  - `write_launch_record(*, agent: str, pane: str, slug: str, cwd: str) -> dict[str, object]` — Atomically publish the identifiers grant needs; raise on OSError.
  - `read_launch_record(agent: str) -> dict[str, object] | None` — The launch record for ``agent``, or None when it is missing/malformed.
  - `write_approval(slug: str, approval_class: str, root: str, *, worktree: str | None = None, now: float | None = None) -> dict[str, object]` — Write ``slug``'s one-shot approval for ``approval_class``; replaces an unused one of the same class.
  - `remove_approval(slug: str, approval_class: str) -> None` — Remove ``slug``'s unused approval, for a grant whose answer never went out.
  - `consume_approval(slug: str, approval_class: str, root: str | None, *, commit_target: str | None = None, top_level_of: Callable[[str], str | None] | None = None, now: float | None = None) -> bool` — Use ``slug``'s approval for ``approval_class`` if a valid one waits: True exactly once per record.
  - `launch_budget_dir(slug: str) -> Path` — The protected directory holding ``slug``'s budget and counted slots.
  - `write_launch_budget(slug: str, limit: int) -> None` — Publish ``slug``'s cap; existing slot files are never reset.
  - `launch_count(slug: str) -> int` — How many counted launches have taken slots for ``slug``.
  - `claim_launch_slots(slug: str, n: int = 1, *, extra: bool = False) -> bool` — Claim ``n`` launch slots with ``O_CREAT|O_EXCL`` files, so exactly one concurrent caller takes each slot.
- Tested by: `test/test_guard_rails_claim.py`, `test/test_guard_rails_provenance.py`, `test/test_herdr_queue_runner.py`, `test/test_herdr_watch_answer.py`, `test/test_migration_lock_adoption.py`, `test/test_worker_policy.py`

### `agent-scripts/worker_run_metrics.py`

worker_run_metrics.py — read-only worker-run metrics report.

- Installed at: `~/.agent-toolkit/scripts/worker_run_metrics.py` (all harnesses)
- Entrypoint: not executable, `#!/usr/bin/env python3`
- CLI (`argparse`): Read-only per-model/harness worker-run metrics report.
  - `--json/-j` — emit output as JSON (a list of row objects)
  - `--quiet/-q`
  - `--verbose/-v`
- Depends on: `agent_toolkit_paths.py`, `analyze_sessions.py`, `cli_common.py`, `herdr_queue_runner.py`, `work_tracker_types.py`
- Public classes:
  - `class Launch` — One resolved launch-log worker record.
  - `class SendbackEvent` — One parsed ``sendback`` journal event and its classification.
  - `class SessionInfo` — Measured data for one joined worker session.
  - `class Row` — Aggregate metrics for one (model, harness) group.
- Public functions:
  - `parse_launches(launch_records: list[dict[str, object]]) -> list[Launch]` — Resolve the launch log's worker records into :class:`Launch` objects.
  - `session_owners(launches: list[Launch]) -> dict[str, Launch]` — Canonical session id -> owning launch (the earliest one referencing it).
  - `compute_report(launch_records: list[dict[str, object]], items: dict[str, dict[str, object]], done_ts: dict[str, str], sendbacks: list[SendbackEvent] | None = None) -> list[dict[str, object]]` — Pure aggregation: launch records + store data -> per-(model, harness) rows.
  - `build_parser() -> argparse.ArgumentParser`
- Tested by: `test/test_worker_run_metrics.py`

### `agent-scripts/worktree.py`

worktree.py — automated worktree creation and dependency bootstrapping.

- Installed at: `~/.agent-toolkit/scripts/worktree.py` (all harnesses)
- Entrypoint: executable, `#!/usr/bin/env python3`
- CLI (`argparse`): Automate worktree creation and dependency bootstrapping.
  - `--quiet/-q`
  - `--verbose/-v`
  - `item` — Backlog item slug, numeric position, or branch name (nargs: ?)
  - `--repo` — Path to git repository
  - `--branch` — Branch name for worktree
  - `--dest` — Explicit destination path for the worktree
  - `--base` — Start point for a newly created branch (default: the item's integration_branch, else HEAD)
  - `--skip-bootstrap` — Skip dependency bootstrapping (default: False)
  - `--force/-f` — Pass --force to git worktree add (default: False)
  - `--json` — Emit structured result as JSON (default: False)
- Explicit exit codes: `1`, `2`
- Failure states: `base-unresolvable`, `bootstrap-failed`, `dest-exists`, `git-failed`, `interrupted`, `invalid`, `marker-write-failed`, `store-unreadable`, `unclassified`, `usage`, `worktree-add-timeout`
- Depends on: `cli_common.py`, `failure_contract.py`, `work_tracker_impl.py`, `work_tracker_storage.py`, `worktree_provenance.py`
- Exceptions:
  - `class WorktreeError(Exception)` — Raised when worktree resolution, creation, or bootstrapping fails.
- Public classes:
  - `class WorktreeState(StrEnum)` — The failure states ``worktree.py`` can name in its footer.
  - `class WorktreeConfig` — Configuration for worktree creation and bootstrapping.
  - `class WorktreeResult` — Outcome of a worktree creation or reuse operation.
- Public functions:
  - `result_payload(result: WorktreeResult) -> dict[str, object]` — JSON payload for a worktree result, shared by both CLIs.
  - `find_repo_for_path(path: Path) -> Path | None` — Find the enclosing git repository's main checkout for a given path.
  - `resolve_backlog_item(slug_or_id: str, items_path: Path | None = None) -> dict[str, object] | None` — Look up a backlog item by slug or numeric position using work_tracker_storage.
  - `resolve_item_repos(item: Mapping[str, object]) -> set[Path]` — Distinct git repositories named by an item's ``related_files``.
  - `resolve_worktree_config(slug_or_id: str | None = None, *, repo: Path | str | None = None, branch: str | None = None, dest: Path | str | None = None, base: str | None = None, skip_bootstrap: bool = False, force: bool = False, quiet: bool = False, items_path: Path | None = None) -> WorktreeConfig` — Resolve worktree target repository, branch name, and destination path.
  - `bootstrap_worktree(worktree_path: Path, *, quiet: bool = False) -> tuple[bool, list[str] | None, list[str]]` — Execute dependency bootstrapping for the target worktree.
  - `create_and_bootstrap_worktree(config: WorktreeConfig) -> WorktreeResult` — Create or reuse a git worktree and bootstrap dependencies.
  - `build_parser() -> argparse.ArgumentParser` — Build command-line parser for worktree.py.
- Tested by: `test/test_work_tracker_footer.py`, `test/test_work_tracker_integration_merge.py`, `test/test_worktree.py`, `test/test_worktree_footer.py`

### `agent-scripts/worktree_provenance.py`

Per-worktree backlog provenance: one explicit marker, shared predicates.

- Installed at: `~/.agent-toolkit/scripts/worktree_provenance.py` (all harnesses)
- Entrypoint: not executable, `#!/usr/bin/env python3`
- CLI: none (library module).
- Depends on: `cli_common.py`
- Public classes:
  - `class WorktreeProvenance` — Git facts that answer "which item owns this directory's worktree?".
  - `class WorktreeInspection` — Facts about one target attributable to a backlog item.
  - `class RunCheckout` — Where a run for an item executes: ``path``, or why it must not run.
- Public functions:
  - `marker_path(git_dir: Path) -> Path` — Where a worktree's provenance marker lives, given its git dir.
  - `read_marker(git_dir: Path | None) -> str | None` — The slug in a git dir's marker, or None when absent/unreadable.
  - `read_marker_for_worktree(worktree_dir: Path | str) -> str | None` — Resolve the worktree's own git dir, then read its marker.
  - `write_marker(worktree_dir: Path | str, slug: str) -> bool` — Stamp the provenance marker in a *linked* worktree.
  - `classify(directory: str | Path) -> WorktreeProvenance | None` — Full provenance snapshot for one directory, or None outside any repo.
  - `worktree_points_at_item(*, marker_slug: str | None, is_linked_worktree: bool, branch: str, item_id: str, in_progress_ids: set[str]) -> bool` — Whether a write in this worktree points at backlog ``item_id``.
  - `branch_name_problem(name: object) -> str | None` — Why ``name`` is not a usable bare local branch name, or None when it is.
  - `inspect_item_worktrees(*, related_files: object, slug: str, cwd: str | Path | None = None, target_branch: str | None = None, warnings: list[str] | None = None) -> list[WorktreeInspection]` — Read-only committed-work facts for every target attributable to ``slug``: linked worktrees marked for the item (marker wins over the branch heuristic), the caller's current checkout when its branch equals the slug, and — only when no attributed worktree exists — each discovered repository's surviving slug branch.
  - `resolve_run_checkout(*, related_files: object, slug: str, in_progress_ids: set[str], target_branch: str | None, cwd: Path | None = None) -> RunCheckout` — The checkout a run for ``slug`` should execute in, or why none may.
  - `read_head(directory: Path) -> tuple[str | None, str | None]` — (HEAD sha, problem) for ``directory``; (None, None) outside any repo.
- Tested by: `test/test_foreman_land.py`, `test/test_guard_rails_claim.py`, `test/test_guard_rails_git_layer.py`, `test/test_ticket_artifacts.py`, `test/test_work_tracker.py`, `test/test_work_tracker_footer_subprocess.py`, `test/test_work_tracker_mutation.py`, `test/test_work_tracker_run_cwd.py`, `test/test_worktree.py`, `test/test_worktree_provenance.py`

---

## 2. Skill and command surface

Workflow availability by harness. Each row is a workflow this repository
ships; the shared workflows are generated from `templates/*.tmpl` by
`gen_skills.py` (and `gen_adversarial_review.py` for `/adversarial-review`), so their
`claude/commands/` copies are rendered ports rather than the canonical
source. Presence below is the file existing in the repo; the description is
the workflow's template plus its generator's capability/parameter tables.

| Workflow | Origin | claude | copilot | opencode | agy | pi | codex |
| --- | --- | --- | --- | --- | --- | --- | --- |
| `/adversarial-review` | template | yes | yes | yes | yes | yes | yes |
| `/analyze-sessions` | template | yes | yes | yes | yes | yes | yes |
| `/backlog-item` | template | yes | yes | yes | yes | yes | yes |
| `/dashboard` | template | yes | yes | yes | yes | yes | yes |
| `/draft-voice` | hand-authored | yes | — | — | — | — | — |
| `/foreman` | template | yes | yes | — | — | — | — |
| `/grill-me` | template | yes | yes | yes | yes | yes | yes |
| `/guidance-audit` | template | yes | yes | yes | yes | yes | yes |
| `/land` | template | yes | yes | yes | yes | yes | yes |
| `/make-skill` | template | yes | yes | yes | yes | yes | yes |
| `/make-verify-skill` | template | yes | yes | yes | yes | yes | yes |
| `/obe-triage` | template | yes | yes | yes | yes | yes | yes |
| `/recap` | template | yes | yes | yes | yes | yes | yes |
| `/retro` | template | yes | yes | yes | yes | yes | yes |
| `/review-diff` | template | yes | yes | yes | yes | yes | yes |
| `/shunt-artifacts` | template | yes | yes | yes | yes | yes | yes |
| `/skill-drift-audit` | hand-authored | yes | — | — | — | — | — |
| `/spec` | template | yes | yes | yes | yes | yes | yes |
| `/standup` | template | yes | yes | yes | yes | yes | yes |
| `/to-tickets` | template | yes | yes | yes | yes | yes | yes |
| `/toolkit-help` | template | yes | yes | yes | yes | yes | yes |

- **`/adversarial-review`** — Send a plan to a non-Claude model for adversarial critique, then iterate — revise, re-send, repeat — until the critique stops surfacing anything new or a round cap is hit. Use when the user wants a second opinion, an outside critique, or to stress-test a plan against a different model.
  - Generated from: `templates/adversarial_review.md.tmpl` by `gen_adversarial_review.py`
  - `claude/commands/{name}.md` is the rendered Claude Code port — edit the template or generator, then regenerate.
  - Installed at: `~/.claude/commands/adversarial-review.md` (claude)
- **`/analyze-sessions`** — Analyze coding-agent sessions across pi, Claude Code, opencode, Copilot CLI, agy, and Codex: calculate token/USD cost rollups, report first-write milestones, total where Copilot AI credits go, list user prompts, or search message transcripts. Use when the user asks about session costs, token usage, Copilot credits, previous prompts, time to first write, or wants to search past coding session transcripts across harnesses.
  - Generated from: `templates/analyze_sessions.md.tmpl` by `gen_skills.py`
  - `claude/commands/{name}.md` is the rendered Claude Code port — edit the template or generator, then regenerate.
  - Installed at: `~/.claude/commands/analyze-sessions.md` (claude)
- **`/backlog-item`** — Runs a work_tracker.py backlog item end-to-end: resolve, worktree, spec (escalating to grill-me only for a genuinely open design branch), adversarial-review critique, execution handoff, TDD implement, verify, commit/merge/push gates, review+approve. Use when the user says 'work on backlog item 4', 'pick up <slug>', 'let's do the next backlog item', or otherwise names a specific item to work end-to-end. Add --auto (optionally with a slug) for an unattended single-item or full-READY-batch run — commit and merge/push gates still stop live, per item.
  - Generated from: `templates/backlog_item.md.tmpl` by `gen_skills.py`
  - `claude/commands/{name}.md` is the rendered Claude Code port — edit the template or generator, then regenerate.
  - Installed at: `~/.claude/commands/backlog-item.md` (claude)
- **`/dashboard`** — surfaces backlog and pending items as a dashboard. use when the user says 'dashboard', 'what's pending', 'show backlog', 'where we at', 'what am i working on', 'open items', or any variant of checking current work status. Renamed from /status to avoid colliding with Claude Code's built-in /status (plan usage/rate-limit view) — a naming collision with a built-in command can silently break custom command loading. (session start is covered by a SessionStart hook — do not run this again unprompted.)
  - Generated from: `templates/dashboard.md.tmpl` by `gen_skills.py`
  - `claude/commands/{name}.md` is the rendered Claude Code port — edit the template or generator, then regenerate.
  - Installed at: `~/.claude/commands/dashboard.md` (claude)
- **`/draft-voice`** — Apply the user's own voice and formatting rules when drafting an outgoing informal peer message on their behalf — a Teams reply, a Slack-style ping, a PR comment to a teammate. Use when asked to 'draft a reply', 'write a Teams message', 'draft a Slack message to my teammate', 'write a PR comment', 'respond to this PR comment', 'draft a message to my coworker', or similar. Do not use for formal drafts (email to a director, a written PR description, a public README) — ask before applying these rules there.
  - Source: `claude/commands/draft-voice.md` (hand-authored)
  - Installed at: `~/.claude/commands/draft-voice.md` (claude)
- **`/foreman`** — Schedule single-item pi, agy or copilot workers in herdr tabs, review their work, send it back via the answer tool or a prompt (agy asks in plain text; Copilot workers use an interactive picker), and land it yourself. Use when the user wants backlog items handed to workers, or says 'foreman', 'run this like a foreman', 'review and send back', 'hand this to pi', 'delegate to a worker', 'run the queue unattended', 'dispatch', 'dispatch these items', or 'dispatch sub agents'.
  - Generated from: `templates/foreman.md.tmpl` by `gen_skills.py`
  - `claude/commands/{name}.md` is the rendered Claude Code port — edit the template or generator, then regenerate.
  - Installed at: `~/.claude/commands/foreman.md` (claude)
- **`/grill-me`** — Interview the user relentlessly about a plan or design until reaching shared understanding, resolving each branch of the decision tree. Use when user wants to stress-test a plan, get grilled on their design, or mentions "grill me".
  - Generated from: `templates/grill_me.md.tmpl` by `gen_skills.py`
  - `claude/commands/{name}.md` is the rendered Claude Code port — edit the template or generator, then regenerate.
  - Installed at: `~/.claude/commands/grill-me.md` (claude)
- **`/guidance-audit`** — Audit this repo's hand-authored, agent-facing docs (AGENTS.md, README.md, STYLE.md, CHANGELOG.md, etc.) for mechanically-broken citations — dead file paths, dead command/flag references — and surface which `##` sections haven't had a human-confirmed review in a while. Use when the user says 'refresh guidance', 'audit the docs', 'check the docs for staleness', 'run guidance-audit', or asks which doc sections need review.
  - Generated from: `templates/guidance_audit.md.tmpl` by `gen_skills.py`
  - `claude/commands/{name}.md` is the rendered Claude Code port — edit the template or generator, then regenerate.
  - Installed at: `~/.claude/commands/guidance-audit.md` (claude)
- **`/land`** — Land finished work from a worktree: the commit approval gate (showing the review-diff triage table), the merge/push/cleanup gate, and, given a backlog slug, the work_tracker review/approve close. Every gate stops for the user. Use when the user says 'land this', 'commit and merge', 'ship it', or when backlog-item delegates its landing step.
  - Generated from: `templates/land.md.tmpl` by `gen_skills.py`
  - `claude/commands/{name}.md` is the rendered Claude Code port — edit the template or generator, then regenerate.
  - Installed at: `~/.claude/commands/land.md` (claude)
- **`/make-skill`** — Author or revise a Claude Code skill (slash command) using a trigger/structure/steering/pruning rubric. Use when the user wants to create a new skill, improve or simplify an existing one, or complains a skill isn't triggering or isn't being followed.
  - Generated from: `templates/make_skill.md.tmpl` by `gen_skills.py`
  - `claude/commands/{name}.md` is the rendered Claude Code port — edit the template or generator, then regenerate.
  - Installed at: `~/.claude/commands/make-skill.md` (claude)
- **`/make-verify-skill`** — Work out how to launch, drive, check and clean up a repo's app, write .agents/skills/verify-app/SKILL.md, and prove it once before handover. Use when the user says 'make a verify skill', 'set up verify-app', or asks for a skill that checks changes in the running app.
  - Generated from: `templates/make_verify_skill.md.tmpl` by `gen_skills.py`
  - `claude/commands/{name}.md` is the rendered Claude Code port — edit the template or generator, then regenerate.
  - Installed at: `~/.claude/commands/make-verify-skill.md` (claude)
- **`/obe-triage`** — Find open backlog items overtaken by events (OBE) -- delivered elsewhere or no longer needed -- and close the ones the user confirms. Use when the user asks 'which of these are OBE', 'what's been overtaken by events', or says 'obe triage'.
  - Generated from: `templates/obe_triage.md.tmpl` by `gen_skills.py`
  - `claude/commands/{name}.md` is the rendered Claude Code port — edit the template or generator, then regenerate.
  - Installed at: `~/.claude/commands/obe-triage.md` (claude)
- **`/recap`** — prints a friendly prose recap of recent activity. use when the user says 'recap', 'what did we do', 'catch me up', 'summary of recent work', or any variant of requesting a recap.
  - Generated from: `templates/recap.md.tmpl` by `gen_skills.py`
  - `claude/commands/{name}.md` is the rendered Claude Code port — edit the template or generator, then regenerate.
  - Installed at: `~/.claude/commands/recap.md` (claude)
- **`/retro`** — Run a retrospective on a coding session and offer environment fixes (pointers, checks, steering, tools) as backlog items.
  - Generated from: `templates/retro.md.tmpl` by `gen_skills.py`
  - `claude/commands/{name}.md` is the rendered Claude Code port — edit the template or generator, then regenerate.
  - Installed at: `~/.claude/commands/retro.md` (claude)
- **`/review-diff`** — Review the staged git diff for bugs before committing: a non-Claude, grounded reviewer (adversarial_review.py review --diff), then triage each finding fix or reject-with-reason, apply simplifications in round 1, fix, re-verify, max 2 rounds, and print a triage table for the commit gate; falls back to a fresh same-model subagent only when the reviewer reports no backend, every eligible one failed, or a missing OS sandbox on this machine. Use when the user says 'review the diff', 'review my changes', 'review before commit', or when backlog-item delegates its review step.
  - Generated from: `templates/review_diff.md.tmpl` by `gen_skills.py`
  - `claude/commands/{name}.md` is the rendered Claude Code port — edit the template or generator, then regenerate.
  - Installed at: `~/.claude/commands/review-diff.md` (claude)
- **`/shunt-artifacts`** — Shunt a ticket worktree's untracked files out of the repo: move personal artifacts (runbooks, demo decks, screenshots) to a per-ticket folder, stage forgotten code, leave junk in place, each after the user confirms its label. Never deletes. Use when the user says 'shunt my artifacts', 'file away my runbook', 'move my notes out of the worktree', 'what is untracked here', or when land delegates its untracked-files step.
  - Generated from: `templates/shunt_artifacts.md.tmpl` by `gen_skills.py`
  - `claude/commands/{name}.md` is the rendered Claude Code port — edit the template or generator, then regenerate.
  - Installed at: `~/.claude/commands/shunt-artifacts.md` (claude)
- **`/skill-drift-audit`** — Audit agent-toolkit's skill docs against the current behavior of the scripts they invoke — stale wording the scripts now contradict, and new script functionality the skills don't use yet — for everything changed since the last audit. Use when the user says 'audit the skills', 'skill drift', 'are the skills stale', 'check the skills against the scripts', or asks after a batch of script changes whether any skills need updating.
  - Source: `claude/commands/skill-drift-audit.md` (hand-authored)
  - Installed at: `~/.claude/commands/skill-drift-audit.md` (claude)
- **`/spec`** — Turn a vague coding task into a structured specification (objective, context, inputs, output format, constraints, evaluation criteria, edge cases, verification steps) before generation begins. Use when the user wants to formalize a task, write a spec, or invokes /spec.
  - Generated from: `templates/spec.md.tmpl` by `gen_skills.py`
  - `claude/commands/{name}.md` is the rendered Claude Code port — edit the template or generator, then regenerate.
  - Installed at: `~/.claude/commands/spec.md` (claude)
- **`/standup`** — Gather assigned work, chat signal, calendar events, pending replies, git commits, and backlog activity into a daily standup draft, saved to a dated file. Use when the user says 'standup', 'prep for standup', or wants their daily status pulled together.
  - Generated from: `templates/standup.md.tmpl` by `gen_skills.py`
  - `claude/commands/{name}.md` is the rendered Claude Code port — edit the template or generator, then regenerate.
  - Installed at: `~/.claude/commands/standup.md` (claude)
- **`/to-tickets`** — Decompose a plan or spec into multiple linked work_tracker.py backlog items — vertical-slice/tracer-bullet tickets joined by blocked_by edges — after confirming the breakdown with the user. Use when the user wants a plan broken into tickets, wants a spec turned into backlog items, or invokes /to-tickets.
  - Generated from: `templates/to_tickets.md.tmpl` by `gen_skills.py`
  - `claude/commands/{name}.md` is the rendered Claude Code port — edit the template or generator, then regenerate.
  - Installed at: `~/.claude/commands/to-tickets.md` (claude)
- **`/toolkit-help`** — Answer how-do-I questions about using agent-toolkit: name the toolkit command, check setup or item state read-only when the answer depends on it, and hand over a prompt to paste. Use when the user asks 'how do I' about the toolkit, 'which command', 'which skill for X', 'what do I do now', 'toolkit help', or how the toolkit's skills connect; not for ordinary coding how-to questions.
  - Generated from: `templates/toolkit_help.md.tmpl` by `gen_skills.py`
  - `claude/commands/{name}.md` is the rendered Claude Code port — edit the template or generator, then regenerate.
  - Installed at: `~/.claude/commands/toolkit-help.md` (claude)

---

## 3. Other harness assets

Everything under the harness directories that is neither a shared script
(section 1) nor a skill document (section 2). A source with no
destination is either read by another file in the repo or seeded by
install.py rather than symlinked — `settings.json` and `opencode.jsonc`
are copy-once seeds for exactly that reason.

| Source | Installed at |
| --- | --- |
| `claude/CORE_INSTRUCTIONS.md` | `~/.claude/CLAUDE.md` (claude), `~/.copilot/copilot-instructions.md` (copilot), `~/.gemini/GEMINI.md` (agy), `~/.pi/agent/AGENTS.md` (pi), `~/.codex/AGENTS.md` (codex) |
| `claude/icons/agy.png` | not symlinked by `links.toml` |
| `claude/icons/claude.png` | not symlinked by `links.toml` |
| `claude/icons/codex.png` | not symlinked by `links.toml` |
| `claude/icons/copilot.png` | not symlinked by `links.toml` |
| `claude/icons/opencode.png` | not symlinked by `links.toml` |
| `claude/icons/pi.png` | not symlinked by `links.toml` |
| `claude/output-styles/ConciseSTE.md` | `~/.claude/output-styles/ConciseSTE.md` (claude) |
| `claude/output-styles/PlainEngineer.md` | `~/.claude/output-styles/PlainEngineer.md` (claude) |
| `claude/settings.json` | not symlinked by `links.toml` |
| `claude/settings.work.json` | not symlinked by `links.toml` |
| `copilot/AGENTS.md` | not symlinked by `links.toml` |
| `copilot/CLAUDE.md` | not symlinked by `links.toml` |
| `copilot/CLAUDE_CODE_PARITY.md` | not symlinked by `links.toml` |
| `copilot/aliases.zsh` | `~/.copilot_aliases` (copilot) |
| `copilot/hooks/agent-stop.json` | `~/.copilot/hooks/agent-stop.json` (copilot, mac, linux) |
| `copilot/hooks/post-tool-use.json` | `~/.copilot/hooks/post-tool-use.json` (copilot, mac, linux) |
| `copilot/hooks/pre-tool-use.json` | `~/.copilot/hooks/pre-tool-use.json` (copilot, mac, linux) |
| `copilot/hooks/session-start.json` | `~/.copilot/hooks/session-start.json` (copilot, mac, linux) |
| `opencode/AGENTS.md` | not symlinked by `links.toml` |
| `opencode/CLAUDE.md` | not symlinked by `links.toml` |
| `opencode/CLAUDE_CODE_PARITY.md` | not symlinked by `links.toml` |
| `opencode/opencode.jsonc` | not symlinked by `links.toml` |
| `opencode/package-lock.json` | not symlinked by `links.toml` |
| `opencode/package.json` | not symlinked by `links.toml` |
| `opencode/plugin/guard-rails.ts` | `~/.config/opencode/plugin/guard-rails.ts` (opencode) |
| `opencode/plugin/notify.ts` | `~/.config/opencode/plugin/notify.ts` (opencode) |
| `opencode/plugin/ruff-format-on-edit.ts` | `~/.config/opencode/plugin/ruff-format-on-edit.ts` (opencode) |
| `opencode/plugins/trust-session.ts` | `~/.config/opencode/plugins/trust-session.ts` (opencode) |
| `opencode/test/guard-rails.test.ts` | not symlinked by `links.toml` |
| `opencode/test/model-picker.test.ts` | not symlinked by `links.toml` |
| `opencode/test/plugins.test.ts` | not symlinked by `links.toml` |
| `opencode/test/ruff-format-on-edit.test.ts` | not symlinked by `links.toml` |
| `opencode/test/trust-state.test.ts` | not symlinked by `links.toml` |
| `opencode/trust-state.ts` | `~/.config/opencode/trust-state.ts` (opencode) |
| `opencode/tsconfig.json` | not symlinked by `links.toml` |
| `opencode/tui/model-picker/tui.ts` | `~/.config/opencode/plugins/model-picker/tui.ts` (opencode) |
| `opencode/tui/permission-gate/tui.ts` | `~/.config/opencode/plugins/permission-gate/tui.ts` (opencode) |
| `opencode/tui/trust-session/tui.ts` | `~/.config/opencode/plugins/trust-session/tui.ts` (opencode) |
| `agy/CLAUDE_CODE_PARITY.md` | not symlinked by `links.toml` |
| `agy/hooks/agy-elapsed.js` | `~/.agent-toolkit/hooks/agy-elapsed.js` (agy) |
| `agy/hooks/agy-elapsed.test.js` | not symlinked by `links.toml` |
| `agy/hooks.json` | not symlinked by `links.toml` |
| `pi/AGENTS.md` | not symlinked by `links.toml` |
| `pi/CLAUDE.md` | not symlinked by `links.toml` |
| `pi/CLAUDE_CODE_PARITY.md` | not symlinked by `links.toml` |
| `pi/extensions/adversarial-review-tool.ts` | `~/.pi/agent/extensions/adversarial-review-tool.ts` (pi) |
| `pi/extensions/compaction-backlog-sync.ts` | `~/.pi/agent/extensions/compaction-backlog-sync.ts` (pi) |
| `pi/extensions/custom-footer.ts` | `~/.pi/agent/extensions/custom-footer.ts` (pi) |
| `pi/extensions/cwd.ts` | `~/.pi/agent/extensions/cwd.ts` (pi) |
| `pi/extensions/decision-registry-tool.ts` | `~/.pi/agent/extensions/decision-registry-tool.ts` (pi) |
| `pi/extensions/delegate-tool.ts` | `~/.pi/agent/extensions/delegate-tool.ts` (pi) |
| `pi/extensions/exit-alias.ts` | `~/.pi/agent/extensions/exit-alias.ts` (pi) |
| `pi/extensions/fatal-error-exit.ts` | `~/.pi/agent/extensions/fatal-error-exit.ts` (pi) |
| `pi/extensions/grill-tool.ts` | `~/.pi/agent/extensions/grill-tool.ts` (pi) |
| `pi/extensions/guard-rails.ts` | `~/.pi/agent/extensions/guard-rails.ts` (pi) |
| `pi/extensions/herdr-blocked-bridge.ts` | `~/.pi/agent/extensions/herdr-blocked-bridge.ts` (pi) |
| `pi/extensions/model-picker.ts` | `~/.pi/agent/extensions/model-picker.ts` (pi) |
| `pi/extensions/notify.ts` | `~/.pi/agent/extensions/notify.ts` (pi) |
| `pi/extensions/pending-plan-surface.ts` | `~/.pi/agent/extensions/pending-plan-surface.ts` (pi) |
| `pi/extensions/permission-gate.ts` | `~/.pi/agent/extensions/permission-gate.ts` (pi) |
| `pi/extensions/philosophy-header.ts` | `~/.pi/agent/extensions/philosophy-header.ts` (pi) |
| `pi/extensions/question-tool.ts` | `~/.pi/agent/extensions/question-tool.ts` (pi) |
| `pi/extensions/ruff-format-on-edit.ts` | `~/.pi/agent/extensions/ruff-format-on-edit.ts` (pi) |
| `pi/extensions/script-lib/script-output.ts` | not symlinked by `links.toml` |
| `pi/extensions/standup-tool.ts` | `~/.pi/agent/extensions/standup-tool.ts` (pi) |
| `pi/extensions/to-tickets-tool.ts` | `~/.pi/agent/extensions/to-tickets-tool.ts` (pi) |
| `pi/extensions/trust-session.ts` | `~/.pi/agent/extensions/trust-session.ts` (pi) |
| `pi/extensions/work-tracker-tool.ts` | `~/.pi/agent/extensions/work-tracker-tool.ts` (pi) |
| `pi/package-lock.json` | not symlinked by `links.toml` |
| `pi/package.json` | not symlinked by `links.toml` |
| `pi/prompts/adversarial-review.md` | `~/.pi/agent/prompts/adversarial-review.md` (pi) |
| `pi/prompts/analyze-sessions.md` | `~/.pi/agent/prompts/analyze-sessions.md` (pi) |
| `pi/prompts/backlog-item.md` | `~/.pi/agent/prompts/backlog-item.md` (pi) |
| `pi/prompts/dashboard.md` | `~/.pi/agent/prompts/dashboard.md` (pi) |
| `pi/prompts/grill-me.md` | `~/.pi/agent/prompts/grill-me.md` (pi) |
| `pi/prompts/guidance-audit.md` | `~/.pi/agent/prompts/guidance-audit.md` (pi) |
| `pi/prompts/land.md` | `~/.pi/agent/prompts/land.md` (pi) |
| `pi/prompts/make-skill.md` | `~/.pi/agent/prompts/make-skill.md` (pi) |
| `pi/prompts/make-verify-skill.md` | `~/.pi/agent/prompts/make-verify-skill.md` (pi) |
| `pi/prompts/obe-triage.md` | `~/.pi/agent/prompts/obe-triage.md` (pi) |
| `pi/prompts/recap.md` | `~/.pi/agent/prompts/recap.md` (pi) |
| `pi/prompts/retro.md` | `~/.pi/agent/prompts/retro.md` (pi) |
| `pi/prompts/review-diff.md` | `~/.pi/agent/prompts/review-diff.md` (pi) |
| `pi/prompts/shunt-artifacts.md` | `~/.pi/agent/prompts/shunt-artifacts.md` (pi) |
| `pi/prompts/spec.md` | `~/.pi/agent/prompts/spec.md` (pi) |
| `pi/prompts/standup.md` | `~/.pi/agent/prompts/standup.md` (pi) |
| `pi/prompts/to-tickets.md` | `~/.pi/agent/prompts/to-tickets.md` (pi) |
| `pi/prompts/toolkit-help.md` | `~/.pi/agent/prompts/toolkit-help.md` (pi) |
| `pi/settings.json` | not symlinked by `links.toml` |
| `pi/test/adversarial-review-tool.test.ts` | not symlinked by `links.toml` |
| `pi/test/compaction-backlog-sync.test.ts` | not symlinked by `links.toml` |
| `pi/test/cwd.test.ts` | not symlinked by `links.toml` |
| `pi/test/decision-registry-tool.test.ts` | not symlinked by `links.toml` |
| `pi/test/delegate-tool.test.ts` | not symlinked by `links.toml` |
| `pi/test/fatal-error-exit.test.ts` | not symlinked by `links.toml` |
| `pi/test/grill-tool.test.ts` | not symlinked by `links.toml` |
| `pi/test/guard-rails.test.ts` | not symlinked by `links.toml` |
| `pi/test/helpers/sanitize-test-env.mjs` | not symlinked by `links.toml` |
| `pi/test/helpers/tap.ts` | not symlinked by `links.toml` |
| `pi/test/herdr-blocked-bridge.test.ts` | not symlinked by `links.toml` |
| `pi/test/model-picker.test.ts` | not symlinked by `links.toml` |
| `pi/test/notify.test.ts` | not symlinked by `links.toml` |
| `pi/test/pending-plan-surface.test.ts` | not symlinked by `links.toml` |
| `pi/test/permission-gate.test.ts` | not symlinked by `links.toml` |
| `pi/test/philosophy-header.test.ts` | not symlinked by `links.toml` |
| `pi/test/question-tool.test.ts` | not symlinked by `links.toml` |
| `pi/test/ruff-format-on-edit.test.ts` | not symlinked by `links.toml` |
| `pi/test/script-output.test.ts` | not symlinked by `links.toml` |
| `pi/test/standup-tool.test.ts` | not symlinked by `links.toml` |
| `pi/test/test-env.test.ts` | not symlinked by `links.toml` |
| `pi/test/to-tickets-tool.test.ts` | not symlinked by `links.toml` |
| `pi/test/toggle-check.test.ts` | not symlinked by `links.toml` |
| `pi/test/work-tracker-tool.test.ts` | not symlinked by `links.toml` |
| `pi/tsconfig.json` | not symlinked by `links.toml` |
| `codex/CLAUDE_CODE_PARITY.md` | not symlinked by `links.toml` |
| `codex/rules/agent-toolkit.rules` | not symlinked by `links.toml` |

---

## 4. Installer entrypoints

Not harness code, but the plumbing that puts everything above in
place. `install.sh` is a POSIX-sh bootstrap with no interface of its
own: it locates a Python 3.12+ interpreter (preferring `python3.14`,
then `python3`) and execs `install.py`, forwarding argv unchanged.

### `install.py`

install.py — agent-toolkit provisioner for macOS/Linux.

- Installed at: not symlinked by `links.toml`
- Entrypoint: executable, `#!/usr/bin/env python3`
- CLI (`argparse`): no `description=` set
  - `--quiet/-q`
  - `--verbose/-v`
  - `--profile`
  - `--harness` — comma-separated harnesses to provision (claude, copilot, opencode, agy, pi, codex), or all: when installing, every harness whose CLI is on PATH; with --check-links, every harness
  - `--rollback`
  - `--wipe`
  - `--force`
  - `--dry-run`
  - `--reseed`
  - `--adopt`
  - `--force-harness`
  - `--uninstall`
  - `--yes`
  - `--check-links`
  - `--report-legacy-env`
  - `--report-uninstalled`
  - `--no-report-uninstalled`
  - `-h/--help`
- Environment: `LOGNAME`, `PATH`, `USER`
- Filesystem constants:
  - `GLOBAL_GIT_HOOKS_PATH_KEY = 'core.hooksPath'`
- Explicit exit codes: `0`, `2`
- Public classes:
  - `class Reporter` — Collects every step that didn't run, for the end-of-run summary.
  - `class Manifest` — Append-only JSON Lines history of every file mutation, across all runs.
  - `class Options` — Validated command-line options for one invocation.
  - `class Context` — Everything a step needs: paths, options, history, and the skip tally.
  - `class CommandResult` — Outcome of one external command: whether it succeeded, and its stdout.
  - `class ManagedService` — One systemd --user service this installer enables/disables/tracks.
- Public functions:
  - `build_context(opts: Options, repo_root: Path | None = None) -> Context` — Assemble a :class:`Context` for a real run on this machine.
  - `resolve_harness_binaries(opts: Options) -> tuple[Options, list[str], list[str]]` — Check the selected harnesses' CLIs against PATH.
  - `parse_args(argv: Sequence[str]) -> Options` — Parse and validate the command line.
  - `run_command(cmd: Sequence[str] | str, *, shell: bool = False, capture: bool = False) -> CommandResult` — Run an external command, returning success rather than raising.
  - `have(executable: str) -> bool` — Return whether ``executable`` is on PATH.
  - `link_applies(spec: LinkSpec, ctx: Context) -> bool` — Return whether ``spec`` should be linked for this run's machine/options.
  - `iter_concrete_links(spec: LinkSpec, ctx: Context) -> Iterator[tuple[Path, Path, str]]` — Expand one ``links.toml`` row into concrete ``(src, dest, relative_src)`` triples.
  - `gather_links(ctx: Context, specs: Sequence[LinkSpec]) -> list[tuple[Path, Path, str, bool]]` — Expand every ``links.toml`` row into concrete triples, once per run.
  - `symlink(ctx: Context, src: Path, dest: Path) -> bool` — Link ``dest`` → ``src``, backing up whatever non-symlink is in the way.
  - `install_symlinks(ctx: Context, links: Sequence[tuple[Path, Path, str, bool]]) -> None` — Link every applicable expanded ``links.toml`` entry.
  - `seed_vscode_settings(ctx: Context) -> list[tuple[str, tuple[str, str]]]` — Seed the Windows-side VS Code settings.json and keybindings.json under WSL.
  - `seed_claude_settings(ctx: Context) -> tuple[str, str]` — Seed ~/.claude/settings.json, if Claude Code was selected.
  - `migrate_herdr_hook_ownership(ctx: Context) -> None` — Move already-installed machines to herdr-owned hook wiring, once.
  - `seed_agy_hooks(ctx: Context) -> tuple[str, str]` — Seed ~/.gemini/config/hooks.json (agy), if agy was selected.
  - `seed_pi_settings(ctx: Context) -> tuple[str, str]` — Seed ~/.pi/agent/settings.json, if Pi was selected.
  - `sync_codex_rules(ctx: Context) -> bool` — Write ``~/.codex/rules/agent-toolkit.rules`` from the generated seed.
  - `compose_personal_instructions(ctx: Context, links: Sequence[tuple[Path, Path, str, bool]]) -> bool` — Write the composed instructions file when a personal overlay exists.
  - `seed_opencode_config(ctx: Context) -> tuple[str, str]` — Seed ~/.config/opencode/opencode.jsonc, if opencode was selected.
  - `merge_opencode_cli_config(ctx: Context) -> None` — Manage the agent-toolkit keybind inside the user's ``cli.json``.
  - `sync_codex_skills(ctx: Context) -> list[str]` — Copy each ``codex/skills/<name>/SKILL.md`` into ``~/.codex/skills/<name>/``.
  - `capture_service_baseline(ctx: Context) -> None` — Capture every managed service's service/linger state, immediately before :func:`enable_managed_services` runs — capturing any later would record the post-install enabled state as baseline and uninstall would never disable anything.
  - `enable_managed_services(ctx: Context) -> None` — Enable and start every managed systemd --user unit (Linux, non-work).
  - `capture_git_hooks_path_baseline(ctx: Context) -> None` — Capture the pre-existing global ``core.hooksPath``, immediately before :func:`install_global_git_hooks_path` runs -- capturing any later would record the origin repo's own already-set value as if it were the original, which would make uninstall "restore" that repo's own path instead of the true pre-install value.
  - `install_global_git_hooks_path(ctx: Context) -> None` — Point global ``core.hooksPath`` at ``githooks-global/``, so every repo without its own local override picks up the no-commit-on-main hook.
  - `capture_uninstall_baseline(ctx: Context, specs: Sequence[LinkSpec], extra_dests: Sequence[Path] = (), protected_dirs: Sequence[Path] = ()) -> None` — Thin shim — implementation in uninstall_exec.
  - `build_preflight_report(ctx: Context) -> dict[str, uninstall_state.Classification] | None` — Thin shim — implementation in uninstall_exec.
  - `build_package_preflight(ctx: Context) -> list[uninstall_state.PackageClassification] | None` — Thin shim — implementation in uninstall_exec.
  - `execute_service_phase(ctx: Context, baseline: uninstall_state.Baseline, ledger: uninstall_state.UninstallLedger) -> None` — Thin shim — implementation in uninstall_exec.
  - `execute_gitconfig_phase(ctx: Context, baseline: uninstall_state.Baseline, ledger: uninstall_state.UninstallLedger) -> None` — Thin shim — implementation in uninstall_exec.
  - `execute_file_symlink_phase(ctx: Context, baseline: uninstall_state.Baseline, report: dict[str, uninstall_state.Classification], ledger: uninstall_state.UninstallLedger) -> None` — Thin shim — implementation in uninstall_exec.
  - `execute_directory_phase(ctx: Context, baseline: uninstall_state.Baseline, report: dict[str, uninstall_state.Classification], ledger: uninstall_state.UninstallLedger) -> None` — Thin shim — implementation in uninstall_exec.
  - `execute_runtime_phase(ctx: Context, report: dict[str, uninstall_state.Classification], ledger: uninstall_state.UninstallLedger) -> None` — Thin shim — implementation in uninstall_exec.
  - `live_package_snapshots(baseline: uninstall_state.Baseline) -> dict[str, dict[str, str] | None]` — Thin shim — implementation in uninstall_exec.
  - `execute_package_phase(ctx: Context, baseline: uninstall_state.Baseline, ledger: uninstall_state.UninstallLedger) -> bool` — Thin shim — implementation in uninstall_exec.
  - `execute_uninstall(ctx: Context, baseline: uninstall_state.Baseline, report: dict[str, uninstall_state.Classification]) -> uninstall_state.UninstallLedger` — Thin shim — implementation in uninstall_exec.
  - `do_uninstall(ctx: Context) -> int` — Thin shim — implementation in uninstall_exec.
  - `write_profile_marker(ctx: Context) -> None` — Mark this machine as work-provisioned, so later plain runs are guarded.
  - `work_guard_blocks(ctx: Context) -> bool` — Return whether a plain personal run must be refused on this machine.
  - `do_rollback(ctx: Context) -> int` — Reverse every file mutation recorded across every past run.
  - `print_summary(ctx: Context, settings: tuple[str, str], opencode: tuple[str, str], vscode: Sequence[tuple[str, tuple[str, str]]] = (), pi_settings: tuple[str, str] = ('', ''), agy_hooks: tuple[str, str] = ('', '')) -> None` — Print the loud end-of-run summary: skips, drift, and next steps.
  - `do_check_links(ctx: Context) -> int` — Audit the live symlinks against ``links.toml`` and report, changing nothing.
  - `run_data_transforms(ctx: Context) -> None` — Upgrade persisted store data for a clean-break rename release.
  - `run_install(ctx: Context, specs: Sequence[LinkSpec]) -> int` — Run every install step in order and return the process exit status.
- Tested by: `test/test_dead_installers_stripped.py`, `test/test_harness_spec.py`, `test/test_install.py`, `test/test_link_inspect.py`, `test/test_orphan_disk_scan.py`, `test/test_orphan_moved_checkout.py`, `test/test_settings_seed.py`

### `uninstall_state.py`

Pristine-state uninstall mode: baseline capture and ownership tracking.

- Installed at: not symlinked by `links.toml`
- Entrypoint: not executable, `#!/usr/bin/env python3`
- CLI: none (library module).
- Public classes:
  - `class Layer` — One capture pass: a timestamp and the ownership-key records from it.
  - `class Baseline` — The full uninstall baseline: immutable first layer, later supplements.
  - `class Transaction` — One package-manager operation's before/after state and provenance.
  - `class Classification`
  - `class UninstallLedger` — Crash-safe, fsynced-per-entry record of completed uninstall actions.
  - `class LockInfo`
  - `class PackageClassification` — One requested-or-introduced package's uninstall classification.
- Public functions:
  - `file_key(path: Path) -> str`
  - `symlink_key(path: Path) -> str`
  - `directory_key(path: Path) -> str`
  - `package_key(manager: str, name: str) -> str`
  - `service_key(manager: str, name: str) -> str`
  - `runtime_key(root: Path) -> str`
  - `gitconfig_key(name: str) -> str`
  - `key_type(key: str) -> str` — Return the ``type`` half of an ownership key string.
  - `capture_file(path: Path, *, blob_dir: Path | None = None) -> dict[str, object]` — Capture a ``file:`` record: present (with size+sha256), absent, or unknown.
  - `capture_symlink(path: Path) -> dict[str, object]` — Capture a ``symlink:`` record: present (with target text), absent, unknown.
  - `capture_directory(path: Path) -> dict[str, object]` — Capture a ``directory:`` record: present, absent, or unknown.
  - `ancestor_directories(path: Path, home: Path) -> list[Path]` — Every directory strictly between ``path``'s parent and ``home``.
  - `capture_tree_manifest(root: Path) -> dict[str, object]` — Full recursive manifest for a small, fully installer-controlled tree.
  - `tree_manifest_matches(root: Path, recorded: dict[str, object]) -> bool` — Whether ``root``'s current tree still matches a recorded tree manifest.
  - `capture_runtime_nvm(home: Path) -> dict[str, object]` — Capture the lightweight ``runtime:<root>`` record for NVM/Node.
  - `runtime_nvm_diverged(home: Path, recorded: dict[str, object]) -> bool` — Whether live NVM state has diverged from its recorded top-level markers.
  - `blob_path(state_dir: Path, digest: str) -> Path`
  - `write_blob(state_dir: Path, content: bytes) -> str` — Write a content-addressed blob, returning its SHA-256 hex digest.
  - `read_blob(state_dir: Path, digest: str) -> bytes | None` — Read a blob's content back, or None if it's missing/unreadable.
  - `record_installed_tree(baseline: Baseline, root: Path) -> None` — Snapshot ``root`` as the installer just produced it.
  - `installed_tree_verdict(baseline: Baseline, root: Path) -> str` — Classify a wholly installer-owned tree for safe wholesale removal.
  - `remove_manifest_tree(baseline: Baseline, path: Path) -> str` — Remove ``path`` wholesale, but only if its :func:`installed_tree_verdict` is ``TREE_UNCHANGED`` — the uninstall-time policy: refuse unless provably unchanged, since refusing is uninstall's safe terminal outcome.
  - `baseline_path(state_dir: Path) -> Path`
  - `baseline_to_dict(baseline: Baseline) -> dict[str, object]`
  - `baseline_from_dict(data: dict[str, object]) -> Baseline`
  - `save_baseline(state_dir: Path, baseline: Baseline) -> None` — Durably write ``baseline.json`` through the shared atomic writer.
  - `load_baseline(state_dir: Path) -> Baseline | None` — Load ``baseline.json``, or None if it's missing, empty, or unparseable.
  - `dpkg_query_command() -> list[str]` — List every installed apt package and its version, tab-separated.
  - `parse_dpkg_query(output: str) -> dict[str, str]` — Parse :func:`dpkg_query_command` output into ``{name: version}``.
  - `rpm_qa_command() -> list[str]` — List every installed dnf/rpm package and its version, tab-separated.
  - `parse_rpm_qa(output: str) -> dict[str, str]` — Parse :func:`rpm_qa_command` output into ``{name: version}``.
  - `npm_ls_global_command() -> list[str]` — List globally installed npm packages as JSON.
  - `parse_npm_ls_global(output: str) -> dict[str, str]` — Parse :func:`npm_ls_global_command` JSON output into ``{name: version}``.
  - `uv_tool_list_command() -> list[str]` — List installed ``uv tool`` packages and their versions.
  - `parse_uv_tool_list(output: str) -> dict[str, str]` — Parse :func:`uv_tool_list_command` output into ``{name: version}``.
  - `apt_remove_command(package: str) -> list[str]` — Pinned apt removal command — never ``purge`` or ``autoremove``.
  - `dnf_remove_command(package: str) -> list[str]` — Pinned dnf removal command — never ``autoremove``.
  - `npm_uninstall_command(package: str) -> list[str]`
  - `uv_tool_uninstall_command(name: str) -> list[str]`
  - `apt_downgrade_command(package: str, version: str) -> list[str]` — Pinned apt downgrade command.
  - `dnf_downgrade_command(package: str, version: str) -> list[str]`
  - `apt_rdepends_command(package: str) -> list[str]`
  - `dnf_whatrequires_command(package: str) -> list[str]`
  - `parse_apt_rdepends(stdout: str) -> list[str] | None` — Reverse-dependency names from ``apt-cache rdepends`` output.
  - `parse_package_name_lines(stdout: str) -> list[str] | None` — Reverse-dependency names from a header-free probe (``dnf repoquery``).
  - `classify_rdepends_result(ok: bool, stdout: str, manager: str) -> str` — Classify a reverse-dependency probe's outcome for removal eligibility.
  - `transaction_to_dict(txn: Transaction) -> dict[str, object]`
  - `transaction_from_dict(data: dict[str, object]) -> Transaction`
  - `record_transaction(baseline: Baseline, *, manager: str, requested: list[str], before: dict[str, str], after: dict[str, str], captured_at: str, epoch: dict[str, str] | None = None) -> Transaction` — Build a :class:`Transaction`, append it to ``baseline``, and return it.
  - `earliest_recorded_version(baseline: Baseline, manager: str, name: str) -> str | None` — ``name``'s true pre-install version for ``manager``, if ever recorded.
  - `downgrade_candidates(baseline: Baseline, manager: str, name: str) -> list[str]` — Versions to try, in order, when downgrading an installer-upgraded package.
  - `classify_ownership_key(key: str, recorded: dict[str, object] | None, live: dict[str, object]) -> Classification` — Classify one ownership key for the uninstall preflight report.
  - `reclassify_rc_file(recorded: dict[str, object] | None, baseline_content: bytes | None, live_content: bytes | None) -> Classification | None` — Override the generic classification for one rc file, if warranted.
  - `reclassify_symlink_destination_pair(file_recorded: dict[str, object] | None, file_live: dict[str, object], symlink_recorded: dict[str, object] | None, symlink_live: dict[str, object]) -> tuple[Classification, Classification] | None` — Jointly reclassify a destination's ``file:``/``symlink:`` key pair.
  - `uninstall_ledger_path(state_dir: Path) -> Path`
  - `uninstall_lock_path(state_dir: Path) -> Path`
  - `parse_lock_text(text: str) -> LockInfo | None`
  - `read_lock(path: Path) -> LockInfo | None`
  - `process_start_time(pid: int) -> int | None` — Read a process's start-time field (field 22) from ``/proc/<pid>/stat``.
  - `is_lock_holder_alive(pid: int, recorded_start_time: int, *, start_time_fn: Callable[[int], int | None] = process_start_time) -> bool` — Whether the recorded lock holder is still running the same process.
  - `acquire_uninstall_lock(state_dir: Path, *, pid: int | None = None, start_time_fn: Callable[[int], int | None] = process_start_time) -> tuple[bool, LockInfo | None]` — Try to acquire the uninstall advisory lock.
  - `release_uninstall_lock(state_dir: Path, pid: int | None = None) -> None` — Release and unlink the lock, only if it's still recorded as ours.
  - `clear_stale_uninstall_lock(state_dir: Path, *, start_time_fn: Callable[[int], int | None] = process_start_time) -> bool` — Remove the lock file if its recorded holder is no longer alive.
  - `classify_package_transactions(baseline: Baseline, live_snapshots: dict[str, dict[str, str] | None]) -> list[PackageClassification]` — Classify every requested/introduced package, in uninstall removal order.
  - `build_service_record(*, enabled: bool | None, active: bool | None, linger: bool | None) -> dict[str, object]` — Build a ``service:`` record from already-probed values.
  - `classify_service(recorded: dict[str, object] | None, live: dict[str, object]) -> Classification` — Classify the watchcommit service/linger key.
  - `build_gitconfig_record(value: str | None) -> dict[str, object]` — Build a ``gitconfig:`` record from an already-read global config value.
  - `classify_gitconfig(recorded: dict[str, object] | None, live: dict[str, object], managed_value: str) -> Classification` — Classify a single global git config key this installer manages.
- Tested by: `test/test_install.py`, `test/test_uninstall_state.py`, `test/test_uninstall_transactions.py`

### `uninstall_exec.py`

uninstall_exec.py — --uninstall execution: preflight, phases, confirmation, cleanup.

- Installed at: not symlinked by `links.toml`
- Entrypoint: not executable, `#!/usr/bin/env python3`
- CLI: none (library module).
- Public classes:
  - `class UninstallOptionsLike(Protocol)` — The install options uninstall execution actually reads.
  - `class ManifestLike(Protocol)` — The install manifest surface uninstall execution actually reads.
  - `class ManagedServiceLike(Protocol)` — Structural stand-in for install.ManagedService (name/unit only).
  - `class LinkSpecLike(Protocol)` — Structural stand-in for link_inspect.LinkSpec (dest only, here).
  - `class CommandResultLike(Protocol)` — Structural stand-in for install.CommandResult.
  - `class UninstallContext(Protocol)` — Structural subset of install.Context used by uninstall execution.
  - `class Deps` — Execution dependencies injected from install.py (resolved at call time).
- Public functions:
  - `capture_destination_records(dests: Sequence[Path], *, home: Path, state_dir: Path, blob_dir: Path | None) -> dict[str, dict[str, object]]` — Baseline records for link destinations: each file, link, backup and parent.
  - `capture_uninstall_baseline(deps: Deps, ctx: UninstallContext, specs: Sequence[LinkSpecLike], extra_dests: Sequence[Path] = (), protected_dirs: Sequence[Path] = ()) -> None` — Capture this run's uninstall baseline layer before any install step runs.
  - `build_preflight_report(deps: Deps, ctx: UninstallContext) -> dict[str, uninstall_state.Classification] | None` — Classify every tracked ownership key, or None if there's no baseline.
  - `build_package_preflight(deps: Deps, ctx: UninstallContext) -> list[uninstall_state.PackageClassification] | None` — Classify every requested/introduced package, or None if there's no baseline.
  - `execute_service_phase(deps: Deps, ctx: UninstallContext, baseline: uninstall_state.Baseline, ledger: uninstall_state.UninstallLedger) -> None` — Disable+stop every owned managed service, then reconcile linger once.
  - `execute_gitconfig_phase(deps: Deps, ctx: UninstallContext, baseline: uninstall_state.Baseline, ledger: uninstall_state.UninstallLedger) -> None` — Restore the pre-install global core.hooksPath value, if this installer owns the current value.
  - `execute_file_symlink_phase(deps: Deps, ctx: UninstallContext, baseline: uninstall_state.Baseline, report: dict[str, uninstall_state.Classification], ledger: uninstall_state.UninstallLedger) -> None` — Execute every owned ``file:``/``symlink:`` action, in pinned order.
  - `execute_directory_phase(deps: Deps, ctx: UninstallContext, baseline: uninstall_state.Baseline, report: dict[str, uninstall_state.Classification], ledger: uninstall_state.UninstallLedger) -> None` — Execute every owned ``directory:`` action, deepest-path-first.
  - `execute_runtime_phase(deps: Deps, ctx: UninstallContext, report: dict[str, uninstall_state.Classification], ledger: uninstall_state.UninstallLedger) -> None` — Remove the NVM root wholesale, if owned and not already done.
  - `live_package_snapshots(deps: Deps, baseline: uninstall_state.Baseline) -> dict[str, dict[str, str] | None]` — Fresh probe results for every manager appearing in recorded transactions.
  - `execute_package_phase(deps: Deps, ctx: UninstallContext, baseline: uninstall_state.Baseline, ledger: uninstall_state.UninstallLedger) -> bool` — Remove/downgrade owned packages, reverse transactions order.
  - `execute_uninstall(deps: Deps, ctx: UninstallContext, baseline: uninstall_state.Baseline, report: dict[str, uninstall_state.Classification]) -> uninstall_state.UninstallLedger` — Perform every safe ``owned`` action, retry-safe via the uninstall ledger.
  - `do_uninstall(deps: Deps, ctx: UninstallContext) -> int` — Preview and execute a pristine-state uninstall.
- Tested by: `test/test_install.py`, `test/test_uninstall_exec_layering.py`

---

## 5. Skill/command doc contract coverage

For each backing script below, every skill/command doc that shows an
example of running it, and whether that example's subcommand and
flags still match the script's real CLI contract. A doc with no shown
invocation of a given script is not listed. `--check` exits `3` (not
`1`) when this section would change, since the fix is editing the
named doc, not regenerating this file.

### `adversarial_review.py`

| Doc | Status |
| --- | --- |
| `agy/skills/adversarial-review/SKILL.md` | OK |
| `agy/skills/grill-me/SKILL.md` | OK |
| `agy/skills/review-diff/SKILL.md` | OK |
| `agy/skills/spec/SKILL.md` | OK |
| `claude/commands/adversarial-review.md` | OK |
| `claude/commands/grill-me.md` | OK |
| `claude/commands/review-diff.md` | OK |
| `claude/commands/spec.md` | OK |
| `codex/skills/adversarial-review/SKILL.md` | OK |
| `codex/skills/grill-me/SKILL.md` | OK |
| `codex/skills/review-diff/SKILL.md` | OK |
| `codex/skills/spec/SKILL.md` | OK |
| `copilot/skills/adversarial-review/SKILL.md` | OK |
| `copilot/skills/grill-me/SKILL.md` | OK |
| `copilot/skills/review-diff/SKILL.md` | OK |
| `copilot/skills/spec/SKILL.md` | OK |
| `opencode/command/adversarial-review.md` | OK |
| `opencode/command/grill-me.md` | OK |
| `opencode/command/review-diff.md` | OK |
| `opencode/command/spec.md` | OK |
| `opencode/skills/adversarial-review/SKILL.md` | OK |
| `opencode/skills/grill-me/SKILL.md` | OK |
| `opencode/skills/review-diff/SKILL.md` | OK |
| `opencode/skills/spec/SKILL.md` | OK |
| `pi/skills/adversarial-review/SKILL.md` | OK |
| `pi/skills/grill-me/SKILL.md` | OK |
| `pi/skills/review-diff/SKILL.md` | OK |
| `pi/skills/spec/SKILL.md` | OK |

### `analyze_sessions.py`

| Doc | Status |
| --- | --- |
| `agy/skills/analyze-sessions/SKILL.md` | OK |
| `agy/skills/retro/SKILL.md` | OK |
| `claude/commands/analyze-sessions.md` | OK |
| `claude/commands/foreman.md` | OK |
| `claude/commands/retro.md` | OK |
| `codex/skills/analyze-sessions/SKILL.md` | OK |
| `codex/skills/retro/SKILL.md` | OK |
| `copilot/skills/analyze-sessions/SKILL.md` | OK |
| `copilot/skills/foreman/SKILL.md` | OK |
| `copilot/skills/retro/SKILL.md` | OK |
| `opencode/command/analyze-sessions.md` | OK |
| `opencode/command/retro.md` | OK |
| `pi/skills/analyze-sessions/SKILL.md` | OK |
| `pi/skills/retro/SKILL.md` | OK |

### `ci_status.py`

| Doc | Status |
| --- | --- |
| `agy/skills/land/SKILL.md` | OK |
| `claude/commands/foreman.md` | OK |
| `claude/commands/land.md` | OK |
| `codex/skills/land/SKILL.md` | OK |
| `copilot/skills/foreman/SKILL.md` | OK |
| `copilot/skills/land/SKILL.md` | OK |
| `opencode/command/land.md` | OK |
| `opencode/skills/land/SKILL.md` | OK |
| `pi/skills/land/SKILL.md` | OK |

### `copilot_author_model.py`

| Doc | Status |
| --- | --- |
| `copilot/skills/adversarial-review/SKILL.md` | OK |
| `copilot/skills/review-diff/SKILL.md` | OK |

### `decision_registry.py`

| Doc | Status |
| --- | --- |
| `agy/skills/grill-me/SKILL.md` | OK |
| `agy/skills/spec/SKILL.md` | OK |
| `claude/commands/grill-me.md` | OK |
| `claude/commands/spec.md` | OK |
| `codex/skills/grill-me/SKILL.md` | OK |
| `codex/skills/spec/SKILL.md` | OK |
| `copilot/skills/grill-me/SKILL.md` | OK |
| `copilot/skills/spec/SKILL.md` | OK |
| `opencode/command/grill-me.md` | OK |
| `opencode/command/spec.md` | OK |
| `opencode/skills/grill-me/SKILL.md` | OK |
| `opencode/skills/spec/SKILL.md` | OK |
| `pi/skills/grill-me/SKILL.md` | OK |

### `foreman_land.py`

| Doc | Status |
| --- | --- |
| `agy/skills/backlog-item/SKILL.md` | OK |
| `agy/skills/land/SKILL.md` | OK |
| `claude/commands/backlog-item.md` | OK |
| `claude/commands/foreman.md` | OK |
| `claude/commands/land.md` | OK |
| `codex/skills/backlog-item/SKILL.md` | OK |
| `codex/skills/land/SKILL.md` | OK |
| `copilot/skills/backlog-item/SKILL.md` | OK |
| `copilot/skills/foreman/SKILL.md` | OK |
| `copilot/skills/land/SKILL.md` | OK |
| `opencode/command/backlog-item.md` | OK |
| `opencode/command/land.md` | OK |
| `opencode/skills/land/SKILL.md` | OK |
| `pi/skills/backlog-item/SKILL.md` | OK |
| `pi/skills/land/SKILL.md` | OK |

### `gen_adversarial_review.py`

| Doc | Status |
| --- | --- |
| `claude/commands/skill-drift-audit.md` | OK |

### `gen_interfaces.py`

| Doc | Status |
| --- | --- |
| `claude/commands/skill-drift-audit.md` | OK |

### `gen_skills.py`

| Doc | Status |
| --- | --- |
| `agy/skills/make-skill/SKILL.md` | OK |
| `claude/commands/make-skill.md` | OK |
| `claude/commands/skill-drift-audit.md` | OK |
| `codex/skills/make-skill/SKILL.md` | OK |
| `copilot/skills/make-skill/SKILL.md` | OK |
| `opencode/command/make-skill.md` | OK |
| `pi/skills/make-skill/SKILL.md` | OK |

### `grill.py`

| Doc | Status |
| --- | --- |
| `agy/skills/adversarial-review/SKILL.md` | OK |
| `agy/skills/grill-me/SKILL.md` | OK |
| `agy/skills/spec/SKILL.md` | OK |
| `agy/skills/to-tickets/SKILL.md` | OK |
| `claude/commands/adversarial-review.md` | OK |
| `claude/commands/grill-me.md` | OK |
| `claude/commands/spec.md` | OK |
| `claude/commands/to-tickets.md` | OK |
| `codex/skills/adversarial-review/SKILL.md` | OK |
| `codex/skills/grill-me/SKILL.md` | OK |
| `codex/skills/spec/SKILL.md` | OK |
| `codex/skills/to-tickets/SKILL.md` | OK |
| `copilot/skills/adversarial-review/SKILL.md` | OK |
| `copilot/skills/grill-me/SKILL.md` | OK |
| `copilot/skills/spec/SKILL.md` | OK |
| `copilot/skills/to-tickets/SKILL.md` | OK |
| `opencode/command/adversarial-review.md` | OK |
| `opencode/command/grill-me.md` | OK |
| `opencode/command/spec.md` | OK |
| `opencode/command/to-tickets.md` | OK |
| `opencode/skills/adversarial-review/SKILL.md` | OK |
| `opencode/skills/grill-me/SKILL.md` | OK |
| `opencode/skills/spec/SKILL.md` | OK |
| `pi/skills/adversarial-review/SKILL.md` | OK |
| `pi/skills/grill-me/SKILL.md` | OK |
| `pi/skills/spec/SKILL.md` | OK |
| `pi/skills/to-tickets/SKILL.md` | OK |

### `guard_rails.py`

| Doc | Status |
| --- | --- |
| `claude/commands/foreman.md` | OK |
| `copilot/skills/foreman/SKILL.md` | OK |

### `guidance_audit.py`

| Doc | Status |
| --- | --- |
| `agy/skills/guidance-audit/SKILL.md` | OK |
| `claude/commands/guidance-audit.md` | OK |
| `codex/skills/guidance-audit/SKILL.md` | OK |
| `copilot/skills/guidance-audit/SKILL.md` | OK |
| `opencode/command/guidance-audit.md` | OK |
| `pi/skills/guidance-audit/SKILL.md` | OK |

### `herdr_queue_runner.py`

| Doc | Status |
| --- | --- |
| `agy/skills/backlog-item/SKILL.md` | OK |
| `claude/commands/foreman.md` | OK |
| `copilot/skills/backlog-item/SKILL.md` | OK |
| `copilot/skills/foreman/SKILL.md` | OK |
| `pi/skills/backlog-item/SKILL.md` | OK |

### `notify.py`

| Doc | Status |
| --- | --- |
| `claude/commands/foreman.md` | OK |
| `copilot/skills/foreman/SKILL.md` | OK |

### `quota_status.py`

| Doc | Status |
| --- | --- |
| `claude/commands/foreman.md` | OK |
| `copilot/skills/foreman/SKILL.md` | OK |

### `setup_check.py`

| Doc | Status |
| --- | --- |
| `agy/skills/toolkit-help/SKILL.md` | OK |
| `claude/commands/toolkit-help.md` | OK |
| `codex/skills/toolkit-help/SKILL.md` | OK |
| `copilot/skills/toolkit-help/SKILL.md` | OK |
| `opencode/command/toolkit-help.md` | OK |
| `pi/skills/toolkit-help/SKILL.md` | OK |

### `standup.py`

| Doc | Status |
| --- | --- |
| `agy/skills/standup/SKILL.md` | OK |
| `claude/commands/standup.md` | OK |
| `codex/skills/standup/SKILL.md` | OK |
| `copilot/skills/standup/SKILL.md` | OK |
| `opencode/command/standup.md` | OK |
| `pi/skills/standup/SKILL.md` | OK |

### `ticket_artifacts.py`

| Doc | Status |
| --- | --- |
| `agy/skills/shunt-artifacts/SKILL.md` | OK |
| `claude/commands/shunt-artifacts.md` | OK |
| `codex/skills/shunt-artifacts/SKILL.md` | OK |
| `copilot/skills/shunt-artifacts/SKILL.md` | OK |
| `opencode/command/shunt-artifacts.md` | OK |
| `opencode/skills/shunt-artifacts/SKILL.md` | OK |
| `pi/skills/shunt-artifacts/SKILL.md` | OK |

### `to_tickets_runner.py`

| Doc | Status |
| --- | --- |
| `agy/skills/to-tickets/SKILL.md` | OK |
| `claude/commands/to-tickets.md` | OK |
| `codex/skills/to-tickets/SKILL.md` | OK |
| `copilot/skills/to-tickets/SKILL.md` | OK |
| `opencode/command/to-tickets.md` | OK |
| `pi/skills/to-tickets/SKILL.md` | OK |

### `work_tracker.py`

| Doc | Status |
| --- | --- |
| `agy/skills/adversarial-review/SKILL.md` | OK |
| `agy/skills/backlog-item/SKILL.md` | OK |
| `agy/skills/dashboard/SKILL.md` | OK |
| `agy/skills/grill-me/SKILL.md` | OK |
| `agy/skills/land/SKILL.md` | OK |
| `agy/skills/obe-triage/SKILL.md` | OK |
| `agy/skills/recap/SKILL.md` | OK |
| `agy/skills/shunt-artifacts/SKILL.md` | OK |
| `agy/skills/spec/SKILL.md` | OK |
| `agy/skills/standup/SKILL.md` | OK |
| `agy/skills/to-tickets/SKILL.md` | OK |
| `agy/skills/toolkit-help/SKILL.md` | OK |
| `claude/commands/adversarial-review.md` | OK |
| `claude/commands/backlog-item.md` | OK |
| `claude/commands/dashboard.md` | OK |
| `claude/commands/foreman.md` | OK |
| `claude/commands/grill-me.md` | OK |
| `claude/commands/land.md` | OK |
| `claude/commands/obe-triage.md` | OK |
| `claude/commands/recap.md` | OK |
| `claude/commands/shunt-artifacts.md` | OK |
| `claude/commands/spec.md` | OK |
| `claude/commands/standup.md` | OK |
| `claude/commands/to-tickets.md` | OK |
| `claude/commands/toolkit-help.md` | OK |
| `codex/skills/adversarial-review/SKILL.md` | OK |
| `codex/skills/backlog-item/SKILL.md` | OK |
| `codex/skills/dashboard/SKILL.md` | OK |
| `codex/skills/grill-me/SKILL.md` | OK |
| `codex/skills/land/SKILL.md` | OK |
| `codex/skills/obe-triage/SKILL.md` | OK |
| `codex/skills/recap/SKILL.md` | OK |
| `codex/skills/shunt-artifacts/SKILL.md` | OK |
| `codex/skills/spec/SKILL.md` | OK |
| `codex/skills/standup/SKILL.md` | OK |
| `codex/skills/to-tickets/SKILL.md` | OK |
| `codex/skills/toolkit-help/SKILL.md` | OK |
| `copilot/skills/adversarial-review/SKILL.md` | OK |
| `copilot/skills/backlog-item/SKILL.md` | OK |
| `copilot/skills/dashboard/SKILL.md` | OK |
| `copilot/skills/foreman/SKILL.md` | OK |
| `copilot/skills/grill-me/SKILL.md` | OK |
| `copilot/skills/land/SKILL.md` | OK |
| `copilot/skills/obe-triage/SKILL.md` | OK |
| `copilot/skills/recap/SKILL.md` | OK |
| `copilot/skills/shunt-artifacts/SKILL.md` | OK |
| `copilot/skills/spec/SKILL.md` | OK |
| `copilot/skills/standup/SKILL.md` | OK |
| `copilot/skills/to-tickets/SKILL.md` | OK |
| `copilot/skills/toolkit-help/SKILL.md` | OK |
| `opencode/command/adversarial-review.md` | OK |
| `opencode/command/backlog-item.md` | OK |
| `opencode/command/dashboard.md` | OK |
| `opencode/command/grill-me.md` | OK |
| `opencode/command/land.md` | OK |
| `opencode/command/obe-triage.md` | OK |
| `opencode/command/recap.md` | OK |
| `opencode/command/shunt-artifacts.md` | OK |
| `opencode/command/spec.md` | OK |
| `opencode/command/standup.md` | OK |
| `opencode/command/to-tickets.md` | OK |
| `opencode/command/toolkit-help.md` | OK |
| `opencode/skills/adversarial-review/SKILL.md` | OK |
| `opencode/skills/grill-me/SKILL.md` | OK |
| `opencode/skills/land/SKILL.md` | OK |
| `opencode/skills/shunt-artifacts/SKILL.md` | OK |
| `opencode/skills/spec/SKILL.md` | OK |
| `pi/skills/adversarial-review/SKILL.md` | OK |
| `pi/skills/backlog-item/SKILL.md` | OK |
| `pi/skills/dashboard/SKILL.md` | OK |
| `pi/skills/land/SKILL.md` | OK |
| `pi/skills/obe-triage/SKILL.md` | OK |
| `pi/skills/recap/SKILL.md` | OK |
| `pi/skills/shunt-artifacts/SKILL.md` | OK |
| `pi/skills/standup/SKILL.md` | OK |
| `pi/skills/toolkit-help/SKILL.md` | OK |

### `worker_run_metrics.py`

| Doc | Status |
| --- | --- |
| `claude/commands/foreman.md` | OK |
| `copilot/skills/foreman/SKILL.md` | OK |

### `worktree.py`

| Doc | Status |
| --- | --- |
| `pi/skills/backlog-item/SKILL.md` | OK |

---

## 6. Skill cross-reference graph

Built by scanning each `claude/commands/*.md` skill's own text for
whole-word mentions of the other skills' names (frontmatter
description included). This regenerates with the rest of the file,
so it cannot silently drift the way hand-written relationship notes
could — if a skill stops mentioning another, or starts mentioning a
new one, `--check` catches it the same as any other stale content.

| Skill | Mentions |
| --- | --- |
| `/adversarial-review` | `backlog-item` |
| `/analyze-sessions` | `backlog-item` |
| `/backlog-item` | `adversarial-review`, `dashboard`, `foreman`, `grill-me`, `land`, `make-skill`, `review-diff`, `shunt-artifacts`, `spec` |
| `/dashboard` | `recap` |
| `/draft-voice` | — |
| `/foreman` | `backlog-item`, `land`, `retro`, `review-diff`, `shunt-artifacts`, `spec` |
| `/grill-me` | `adversarial-review`, `spec` |
| `/guidance-audit` | — |
| `/land` | `backlog-item`, `dashboard`, `review-diff`, `shunt-artifacts`, `spec` |
| `/make-skill` | `adversarial-review`, `draft-voice`, `grill-me`, `guidance-audit`, `obe-triage`, `spec`, `standup`, `to-tickets` |
| `/make-verify-skill` | `land` |
| `/obe-triage` | — |
| `/recap` | — |
| `/retro` | — |
| `/review-diff` | `backlog-item`, `land`, `spec` |
| `/shunt-artifacts` | `foreman`, `land`, `review-diff` |
| `/skill-drift-audit` | `land` |
| `/spec` | `adversarial-review`, `backlog-item`, `grill-me` |
| `/standup` | `dashboard`, `land` |
| `/to-tickets` | `adversarial-review`, `grill-me`, `spec` |
| `/toolkit-help` | `adversarial-review`, `backlog-item`, `dashboard`, `foreman`, `grill-me`, `guidance-audit`, `make-verify-skill`, `obe-triage`, `retro`, `spec` |
