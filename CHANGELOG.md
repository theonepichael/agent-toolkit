# Changelog

agent-toolkit ships as numbered releases. Each release is an annotated git tag,
`release-<n>`, on the commit that completes it. The tags are what the
fork-installed machine merges (see `docs/fork-machine-updates.md`). Personal
machines install from `main`, which is always at or past the latest release.

A release that **upgrades stored data** says so in its section. Its install
rewrites or moves store files, which `install.sh --rollback` does not undo, so the only
recovery from a bad data release is to roll forward. Each rename release in
the clean-break series also lists its renamed environment variables, which
keep working under the old name, with a warning, until the release named in
the warning. Run `./install.sh --report-legacy-env` to see any still set.

## release-10 — unreleased

- **A personal instructions overlay, composed by the installer.** Put your own
  rules in `~/.agent-toolkit/personal-instructions.md` (under
  `$AGENT_TOOLKIT_HOME` when set) and `install.py` writes
  `~/.agent-toolkit/generated/CORE_INSTRUCTIONS.md` — core, a do-not-edit
  marker, your file — and links all five global instructions files to it.
  With no overlay nothing changes. Each run recomposes; `--check-links` and
  the SessionStart link check report a copy that no longer matches as
  `stale-composed`, and an unreadable overlay fails the run and leaves the
  instruction links as they were. Rollback and uninstall remove the composed copy and
  never your file.

  The installer no longer defers anything to a downstream overlay repo: the
  `AGENT_TOOLKIT_INSTALL_WRAPPER` marker is gone, and a direct run on a
  machine that also has a personal overlay checkout now links the
  instruction files and sets the global git hooks path itself. **Before
  upgrading such a machine, copy the overlay to
  `~/.agent-toolkit/personal-instructions.md`**, or the next direct run links
  the bare core and drops your personal rules.

- **`review-diff` falls back only when the reviewer says it may.** Any nonzero
  exit used to license the same-model reviewer, including a bad argument, an
  oversized diff or a quota cooldown. `adversarial_review.py review` now ends
  every exit-1 failure with a recovery step (`next:`) and one outcome line:
  `fallback=eligible-exhausted`, `fallback=no-backend` and
  `fallback=no-sandbox` permit the fallback, `reason=<outcome>` does not, and
  neither does a missing line. `fallback=no-sandbox` is the grounded
  `--diff` review on a host with no working OS sandbox: it falls back to the
  same-model reviewer, while a plan critique still refuses with a next step
  naming `--text-only`. **Two cases that
  used to fall back no longer do:** every candidate is the author's own model
  family, and every eligible backend is in quota cooldown. Both now report
  `no review ran`.

- **Codex's permission rules are compiled from the one matrix.**
  `gen_permissions.py` now renders `codex/rules/agent-toolkit.rules` from
  `permission_matrix.py`, beside the Claude, opencode and Pi seeds, and
  `--check` fails on drift as it does for the other three. `install.py` writes
  it on every run to `~/.codex/rules/agent-toolkit.rules` with the seeding
  machine's home substituted for `~` (a stale or symlinked copy is replaced,
  the way Codex's skills already are), and rollback, uninstall, `--dry-run` and
  `--audit-live` cover it (it has no `links.toml` row, so `--check-links` does
  not). A downstream overlay
  repo can drop its hand-kept `~/.codex/rules/default.rules` (and its
  `links.toml` row) once this is installed, because nothing there is toolkit
  policy any more.

  The file is deliberately *not* Codex's own `default.rules`: Codex appends
  the approvals its TUI records to that file, so writing that one would either
  go stale or discard them, and Codex silently ignores a symlinked `.rules` file
  (probed on 0.174.0, which also confirmed every `.rules` file in the
  directory is loaded). Three Codex limits are documented rather than papered
  over: its patterns are exact argv prefixes with no wildcard element, so
  `git -C <dir> …` and bare commands cannot be expressed and fall back to a
  prompt; a fence that hinges on a wildcard inside a token drops its own
  allow (`git checkout -b *`, `git worktree add *`); and a command containing
  shell expansion (`~`, an assignment) is not split by Codex, which is why
  the live copy carries absolute paths. Every drop is in the safe direction —
  Codex prompts where the matrix asks — and an unrepresentable *deny* fails
  the generator instead of disappearing.

- **`~/.codex` joins the sandbox's guarded home subtrees.** The test
  bootstrap used to deny writes to `~/.claude`, `~/.config`,
  `~/.local/state/agent-toolkit` and `~/.agent-toolkit` only; with a seeded
  Codex rules file a leaked test write there would now be real damage, so it
  is guarded like the rest.

- **Backlog routing no longer reads slug prefixes.** An item's target repo
  now comes from its `related_files` (resolved through git), and a worker
  may take it only when those resolve to exactly one repo that is not listed
  in `worker_unsafe_repos` in `<toolkit-root>/data/backlog/config.json`, and
  the item has not opted out with `no_worker`. The hardcoded prefix tables
  (`REPO_PREFIXES`, `WORKER_SAFE_PREFIXES`, `KNOWN_PROJECT_PREFIXES`,
  `HARNESS_REPO`), `prefix_of`/`is_worker_safe` and `add`'s prefix-mismatch
  reminder are gone. `ready --repo <name>` filters by the derived repo;
  `ready --prefix` stays as a plain slug filter. `ready`'s `serial_safe` field
  now always equals `worker_safe` and is deprecated. The dashboard clusters
  items by the slug's first word (so `iron-lb-*` shows under `iron`), which
  keeps item numbering independent of the filesystem. Rules:
  `docs/backlog-items.md`.

  **Before installing, on every machine:** list each repo a worker must
  never edit in `worker_unsafe_repos` — the repo holding your harness configuration, and on
  a fork every work repo. Items used to be refused by prefix (`meta-`,
  `work-`, any unknown prefix); now a single-repo item in any unlisted repo
  is worker-safe. A malformed config file refuses launches rather than
  reading as empty.

- **`foreman_land.py land` refuses repositories not on an allow list.** The
  backlog config gains `land_allowed_repos`, empty by default and keyed on
  the main checkout's directory name like `worker_unsafe_repos`. A listed
  repository lands as before; an unlisted one, or an unreadable or malformed
  config, refuses before evidence is recorded or anything is merged, pushed
  or cleaned up. **Before landing on a machine, list each repository you
  land**: the foreman skill stops an unlisted repository at its reviewed local
  branch. Rules: `docs/backlog-items.md`.

## release-9 — 2026-12-10

- **Clean-break rename 6 (`dev_status` → `work_tracker`):** the backlog tool's
  module family is renamed `agent-scripts/dev_status{,_commands,_formatting,_impl,_mutation,_read,_storage,_types}.py`
  → `work_tracker{…}.py`, and its CLI is `work_tracker.py`. The Pi extension
  `dev-status-tool.ts` → `work-tracker-tool.ts` registers the native tool as
  `work_tracker` (its parameters are unchanged). Every generated skill in all
  six harnesses, `claude/CORE_INSTRUCTIONS.md`, `README.md`, `GLOSSARY.md`,
  `AGENTS.md`, the parity and architecture docs, `INTERFACES.md`, `links.toml`
  and the Claude, opencode and Pi permission seeds (via
  `permission_matrix.py`) name the new script, and instructions set
  `WORK_TRACKER_AGENT=1`. Unchanged: the store directory `backlog/`, the word
  "backlog" in commands and prose, every skill name, and the compact
  `[<cmd>] slug=… status=… rev=…` confirmation line. A downstream overlay
  repo's `dev_status_sync.py` keeps its name until the window below closes: it is
  called over SSH between machines, so renaming it on one machine would break
  sync mid-rollout.
- **A forwarder keeps the old CLI path working (removal-tagged).** Unlike
  release-8, this rename keeps an alias for the script itself, because agents,
  in-flight sessions, the other machines, other repos' docs and every
  permission pattern type the old path. `~/.agent-toolkit/scripts/dev_status.py`
  stays installed: it prints one stderr line (`dev_status.py is now
  work_tracker.py; this forwarder is removed once every machine is switched`)
  and runs `work_tracker_impl.main()` with argv untouched, so stdout, exit
  codes and `--if-rev` behaviour are identical. Usage and help text name
  `dev_status.py` when reached through it. It forwards the CLI only:
  `import dev_status` is not supported. The permission seeds keep the old
  `dev_status.py`, `DEVSTATUS_AGENT=1 …` and `env DEVSTATUS_AGENT=1 …` allows
  and the old `prune*` deny for the same window, so an unattended worker on an
  unswitched instruction set is never stalled by a prompt.
- **Renamed environment variables (fallback until the window closes).** All
  eight `DEVSTATUS_*` variables become `WORK_TRACKER_*`: `_AGENT`,
  `_VERIFIER_TOKEN_FILE`, `_RECAP_DISABLE`, `_HARNESS`,
  `_RECAP_TIMEOUT_SECONDS`, `_RECAP_DEBOUNCE_SECONDS`, `_CLAIM_TTL_SECONDS`
  and `_RECAP_AGY_MODEL`. The precedence is release-8's: a set new name wins,
  even blank; otherwise the old name is read with one stderr deprecation line
  per variable per process, so the stdout confirmation line agents verify is
  unchanged.
- **How the window closes.** There is one user, so the forwarder, the
  `DEVSTATUS_*` rows and the old permission patterns are removed when every
  machine is switched, not after a fixed number of releases.
  `--report-legacy-env` sees only its own process's environment, so it
  cannot prove that no caller remains. The window closes when, on every
  machine: (a) `git grep -i -E 'dev[_-]?status|DEVSTATUS'` in every checkout
  (agent-toolkit, the work fork, the overlay repo, iron-logbook, mvc2-cloud) hits only
  historical records and the transition pieces themselves; (b) the installed
  live configs (Claude settings, `opencode.jsonc`, Codex rules, Pi's
  permission gate) and any scheduled entry points (crontab, systemd user
  units, shell aliases) name no old form; and (c) `--report-legacy-env` is
  clean in a fresh login shell. The removal pass then deletes the forwarder,
  the env rows and the old patterns, and renames the overlay repo's
  `dev_status_sync.py`.
- **Timing label.** Backlog-command spans in the opt-in timing log now carry
  `"script": "work_tracker"`. Older spans keep `"dev_status"`; nothing filters
  on the label, so nothing restarts from zero.
- **Historical records keep their spelling.** Backlog ids, grill files,
  CHANGELOG history, other repos' historical reports, and the per-worktree
  provenance marker file `$(git rev-parse --git-dir)/devstatus_item` (a
  persisted name in every existing worktree) are not rewritten.
  - **Roll out between runs.** No worker may be running during the install.
    herdr restores and resumes saved Pi sessions after a restart, so a
    pre-release-9 Pi session can come back calling the old `dev_status` native
    tool: close every Pi session (`herdr agent list`) before installing, and
    afterwards close and restart any Pi pane that resumed an old session. A
    missed one gets an unknown-tool error and falls back to the CLI forwarder.
  - **Per-machine steps, in this order:**
    1. Pull, then immediately run the installer explicitly with this machine's
       own harness list (include `codex` wherever Codex is used) and profile:
       the overlay wrapper where one exists, otherwise
       `./install.sh --harness=... --profile=<profile>` (release-8 step 1
       explains why `postMergeInstall` is not enough).
    2. **Before `--check-links`**, confirm that the old module destinations
       `~/.agent-toolkit/scripts/dev_status_{commands,formatting,impl,mutation,read,storage,types}.py`
       and `~/.pi/agent/extensions/dev-status-tool.ts` are gone, dangling links
       included. `~/.agent-toolkit/scripts/dev_status.py` must remain and point
       at the forwarder. Check a leftover's target before removing it.
    3. Codex skills are copied, not linked: `grep -rliE 'dev[-_]?status|DEVSTATUS' ~/.codex/skills/`
       must print nothing. A hit is a copy the install didn't refresh (rerun
       it with `codex` in the harness list). While there, delete a leftover
       `~/.codex/skills/second-opinion/` from release-8 step 4.
    4. Close every Claude Code session, then add the `work_tracker.py` forms
       to the copy-once live files: in `~/.claude/settings.json` and
       `~/.config/opencode/opencode.jsonc` (where it exists), add the plain,
       `WORK_TRACKER_AGENT=1` and `env WORK_TRACKER_AGENT=1` allows beside
       their `dev_status.py` twins, and the `work_tracker.py prune*` denies
       (last in opencode's last-match-wins map). Keep the old forms until the
       window closes. Don't use `settings_seed_drift_check.py fix`; it only
       adds seed entries. Verify with
       `python3 ~/.agent-toolkit/scripts/gen_permissions.py --audit-live`
       before any worker starts.
    5. Rename every `DEVSTATUS_*` variable in your shell config to
       `WORK_TRACKER_*`. In a fresh shell, `./install.sh --report-legacy-env`
       must not list a `DEVSTATUS_*` name.
    6. Run `./install.sh --check-links` with the same `--harness` and
       `--profile` values.
    7. Start fresh Claude Code, Copilot, opencode, agy, Pi and Codex sessions.
       The session-start dashboard now runs through `work_tracker.py`.
    8. Run `python3 ~/.agent-toolkit/scripts/rename_transition.py checklist
       dev_status work_tracker --release release-9`, then the same for
       `dev-status work-tracker` and `DEVSTATUS WORK_TRACKER`, each once more
       with `--file ~/.claude/settings.json --file ~/.config/opencode/opencode.jsonc`.
       Where `~/.claude/CLAUDE.md` is composed from a personal overlay, edit
       the overlay's source.
  - **The fork-installed work machine** additionally merges the `release-9`
    tag and runs the step 8 checklist over its fork-only files (its Jira and
    contact tooling may name `dev_status` or `import dev_status`, which the
    forwarder does not serve). Other checkouts: iron-logbook's `AGENTS.md`
    still names `dev_status.py`, which the forwarder serves until it is
    updated.

- **`settings_seed_drift_check.py fix` now removes every allowlist bypass it
  reports:** the detector used to judge by pattern key alone, so a live
  `deny` on a broad pattern such as `WORK_TRACKER_AGENT=1 python3 *` was
  reported as "still allowed"; the fix path stripped only `xargs *` and
  `awk *`, leaving the other reported broad allows active while claiming a
  repair. `check` now reports only `allow` verdicts and `fix` removes
  exactly the patterns `check` reports, in one pass, while preserving live
  `deny`/`ask` rules and seed-present patterns. Adoption of a generated
  opencode seed still refuses any curated key, without calling a `deny` a
  bypass.

- **`herdr_queue_runner.py`'s agy launch checks read agy's own state, not its
  screen:** three launch decisions were made from rendered or anecdotal text,
  so a reflowed pane or a reworded log changed them. (1) Prompt delivery was
  polled for in the pane snapshot and re-sent when agy had wrapped the echo;
  it is now confirmed from `~/.gemini/antigravity-cli/history.jsonl` — the
  record agy writes per submitted prompt, matched by append-after-baseline,
  workspace and exact prompt — and there is no re-send path at all: an
  unconfirmable delivery raises `prompt_unconfirmed` saying the prompt was
  already submitted, leaving the tab for the operator. (2) `check_agy_login`
  grepped `cli.log` for one English sentence and waved a reworded one through;
  it now runs `agy usage` and decides from its exit status alone (any non-zero
  refuses, carrying the exit code and a masked excerpt of agy's own output),
  and no longer inspects the credential file. (3) The workspace-trust
  diagnosis matched the dialog's on-screen wording; it now reads
  `settings.json`'s `trustedWorkspaces` and reports a missing entry as a
  *possible* cause under the original failure. An agy launch can therefore
  now refuse where it used to proceed — by design, and loudly.

- **`adversarial_review.py` refuses a routing mode as `--author-model`:**
  `--author-model auto` used to resolve to a model family literally named
  `auto` — one no reviewer has — so it excluded nobody while the critique
  header printed `author family auto` as if the exclusion had worked. `review`
  and `panel` now refuse the value (exit 1, one line) before any family is
  resolved or any backend probed, naming
  `~/.agent-toolkit/scripts/copilot_author_model.py` as the lookup a Copilot
  `--model auto` session should use instead. The comparison is the same
  `_family_token` the family side resolves, so provider-prefixed
  (`openrouter/auto`) and suffixed (`auto:free`) spellings are refused too,
  while a real id that merely contains the word (`claude-auto-4`,
  `autoglm-9b`) still excludes its family. It runs before
  `ADVERSARIAL_REVIEW_FAMILY_ALIASES` is parsed, so an `auto=<family>` alias
  cannot unmask it, and `--prompt-only` is unaffected (it never resolves a
  family).

- **A Copilot session on `--model auto` resolves its own routed model for
  `--author-model`:** Copilot never tells its own agent which model it is
  running — the shell tool's environment carries `COPILOT_AGENT_SESSION_ID`
  and no model variable — so both generated Copilot skill copies
  (`review-diff`, `adversarial-review`) left an `auto` session exactly one
  executable branch: drop `--author-model` and record `author family
  unknown`, which lets a same-family reviewer answer. They now name the
  lookup. The new `~/.agent-toolkit/scripts/copilot_author_model.py` prints
  the model the session is actually routed to — the latest
  `session.usage_record` event's `data.usage.model` in the session's own
  `events.jsonl`, under `$COPILOT_HOME` or `~/.copilot` — and both copies say
  to pass that id, dropping the flag only when it prints nothing. Every other
  harness's copy, and the pinned-model guidance, are unchanged.

- **`adversarial_review.py panel` seats panelists by model family:** a
  panelist is now a `(backend, model)` slot, not a whole backend. `--backends`
  keeps its meaning (one panelist per named backend, at least 2 distinct), and
  omitting it seats one panelist per distinct model family over every eligible
  backend's model pool — so a Copilot-only machine whose pool holds several
  families runs a real panel instead of dying on "panel needs at least 2
  distinct backends". Families are the same `_family_token` guess plus
  `ADVERSARIAL_REVIEW_FAMILY_ALIASES` resolution that slot rotation and
  `review --author-model` use, and the roster is built from the same
  `_attempts_for` slot list. `panel` also gained `--author-model`: the author's
  family is dropped from either roster, and fewer than 2 distinct families
  after that is an error naming the families found. Failure lines and the
  transcript name a repeated backend as `backend (model)`, and `panel-worker`
  gained the internal `--model-index` its parent passes to pin a pool entry;
  `review`'s rotation and exclusion are untouched.

- **`adversarial_review.py` slot rotation:** rounds of one keyed review now
  rotate over `(backend, model)` slots, not whole backends. The next round
  sorts failed slots last (a failed pool model stays demoted for the rest of
  the run, not just the process), then prefers the least recently served model
  family — `_family_token` plus `ADVERSARIAL_REVIEW_FAMILY_ALIASES`, the same
  resolution `--author-model` uses — then the least recently served backend,
  then the least recently served slot. A single-backend machine whose pool
  holds several families now gets a different family per round instead of
  `pool[0]` every time; with one family per backend the order is unchanged.
  Run state gained `served_slots`/`failed_slots` as `[backend, model]` pairs
  beside the existing `served`/`failed` backend lists, which keep their
  meaning so a pre-slot state file still loads (with an empty slot history, so
  its rotation restarts from the top of the priority order). `--backend` and
  `--model-index` still turn rotation off. A rotating review now parses
  `ADVERSARIAL_REVIEW_FAMILY_ALIASES` even without `--author-model`, because
  family order drives its selection: an unusable mapping is the same
  configuration error it already was for `--author-model`, never silently
  ignored.

- **`adversarial_review.py review --author-model`:** the reviewer is now kept
  off the *author's model family* instead of the author's harness. Pass
  `--author-model <own model id>` and every candidate whose model resolves to
  that family (leading-letters heuristic, correctable with
  `ADVERSARIAL_REVIEW_FAMILY_ALIASES=token=family,...`) is dropped from
  priority-order selection, including pool entries, single-model overrides and
  agy's default; all candidates excluded is the usual exit-1
  `NoBackendAvailableError`, now naming the family. Exclusion is
  priority-order only (the same rule `--exclude-backend` follows): a
  `--model-index` pin, or a single-model override, runs the named model
  unchanged. The
  critique header gained `author family <token>` (or `author family unknown`
  when the flag is omitted, which excludes nothing) and `reviewer family
  unknown` when the serving model cannot be resolved; `probe` rows gained
  `family`. `--exclude-backend` keeps its meaning and is now the blunter tool.
  Generated `review-diff`/`adversarial-review` skills pass the new flag instead
  of `--exclude-backend <own harness>`, which on a single-backend machine
  excluded everything and forced the same-model fallback; pi's native tool
  gained `authorModel`.

- **Breaking — swarm removed (clean break):** the `/swarm` skill, pi's
  orchestrator extension (`swarm-tool.ts`, `swarm-amend-ack.ts`, `swarm-lib/`),
  the Copilot swarm plugin and its build script, `backlog-item --swarm`/`--serial`,
  and `herdr_queue_runner.py launch --swarm`/`--serial`/`--items`/`--exclude`,
  `restart` and `plan` are gone. `launch --slug` is now required, and Copilot
  workers start without a plugin. The foreman is how backlog items reach
  workers; an unattended foreman mode is tracked separately. The worker digest
  capture variable is renamed `PI_SWARM_CAPTURE_FILE` → `PI_WORKER_CAPTURE_FILE`
  (no fallback: only `launch --handoff` sets it). `fatal-error-exit.ts` still
  exits a crashed unattended pi worker but no longer writes the swarm
  outcome sidecar. `ready` still reports `serial_safe`, which agy/codex launches
  use as their delegation check. **This machine:** after installing, the
  orphaned links (`~/.claude/commands/swarm.md`,
  `~/.pi/agent/extensions/swarm-tool.ts`, `swarm-amend-ack.ts`, `swarm-lib`)
  are removed by `install.sh`. Before deleting leftover
  `~/.pi/agent/state/swarm-*` run files by hand, check any
  `swarm-*-capture-*.json` for offers a closed orchestrator never relayed.

- **`settings_seed_drift_check.py`:** `check` now compares Claude's
  `permissions.allow`/`deny`/`ask` rule lists unordered (via
  `settings_seed.settings_drift_keys`), so the order `fix` itself appends
  rules in no longer reads as drift — while a genuinely missing or extra rule
  still does. `check` also exits 1 whenever it reports drift (it used to exit
  0). The work profile's SessionStart hook now runs the new `check --hook`
  form, which prints the same messages and always exits 0: Claude Code adds a
  zero-exit hook's stdout to session context but not a non-zero one's.
  **Existing work installs:** `~/.claude/settings.json` is a copy-once seed, so
  an already-installed copy keeps the old hook command until repaired (that
  first session's drift notice can still be missed). Run
  `python3 ~/.agent-toolkit/scripts/settings_seed_drift_check.py fix` to
  rewrite the hook from the seed, or re-run the installer with reseed.

### release-9: `dev_status` -> `work_tracker` checklist

- [x] Defining source file renamed (the eight `dev_status*.py` modules → `work_tracker*.py`; Pi `dev-status-tool.ts` → `work-tracker-tool.ts`, tool `work_tracker`)
- [x] Every Python import updated (the family plus `backlog_claim_lookup.py`, `guard_rails.py`, `herdr_queue_runner.py`, `to_tickets_runner.py`, `worktree.py`)
- [x] `links.toml` destination and manifest entry updated (one row per new module and the Pi extension; the forwarder row removal-tagged)
- [x] `install.py` / `install.sh` references updated (`install.py` names the CLI only through `links.toml`; its remaining `dev_status_sync.py` comment names the overlay repo's sync script, which keeps its name)
- [x] Workflow files regenerated, per harness, from templates — never hand-edited
- [x] Generator parameter tables updated (`permission_matrix.py` compiled by `gen_permissions.py`, both names during the window; `gen_skills_params.py`)
- [x] `INTERFACES.md` regenerated (lists `WORK_TRACKER_*`)
- [x] `GLOSSARY.md` term added with its first-use definition (*work tracker*, formerly `dev_status`)
- [x] `README.md` references updated
- [x] Tests and fixtures updated; drift checks pass
- [x] Persisted field or value transform written, with a version bump (N/A: the store carries no `dev_status` value; the timing label switches with no transform; the `devstatus_item` worktree marker keeps its name)
- [x] Environment variable fallback added with a deprecation warning (8 `LEGACY_ENV` rows, removed with the forwarder when the window closes)
- [x] Manual-edit checklist emitted for external instruction files (`rename_transition.py checklist`, three spellings; each machine runs its own scan at rollout, per step 8)
- [x] No undocumented alias left behind, except the forwarder, the env-var fallback rows and the old permission patterns, all removal-tagged

## release-8 — 2026-12-04

- **Clean-break rename 5 (`second_opinion` → `adversarial_review`):** renamed
  `agent-scripts/second_opinion.py` → `adversarial_review.py` (its `[...]`
  stderr prefix now reads `[adversarial_review]`, and a critique's header
  reads `Adversarial review via <backend>:`), `gen_second_opinion.py` →
  `gen_adversarial_review.py`, `templates/second_opinion.md.tmpl` →
  `adversarial_review.md.tmpl`, the `/second-opinion` workflow →
  `/adversarial-review` in all six harnesses (regenerated), and the Pi
  extension `second-opinion-tool.ts` → `adversarial-review-tool.ts` (tool
  `second_opinion` → `adversarial_review`; its parameters are unchanged).
  The round-cap and output-lock messages, the panel transcript markers
  (`<!-- adversarial_review.panel (tool-written) -->`) and the dashboard's
  review-health prefix (`adversarial-review:`) follow. Every skill that
  calls the script, `links.toml`, the Claude and opencode permission seeds
  (via `permission_matrix.py`), the opencode adversary agents' descriptions,
  `INTERFACES.md`, `GLOSSARY.md`, `claude/CORE_INSTRUCTIONS.md`, docs and
  tests are updated. Asking for "a second opinion" still triggers the
  workflow. There is no alias.
- **Renamed environment variables (fallback until release-9).** All 16
  `SECOND_OPINION_*` variables become `ADVERSARIAL_REVIEW_*`:
  `_TIMEOUT_SECONDS`, and for each of `CODEX`, `AGY`, `PI`, `OPENCODE` and
  `COPILOT` the `_<BACKEND>_MODEL`, `_<BACKEND>_MODEL_POOL` and
  `_<BACKEND>_TIMEOUT_SECONDS` variables. This is the first rename to use
  `rename_transition.py`'s `LEGACY_ENV` fallback. Within each variable the
  new name wins whenever it is set, even to an empty value; otherwise the old
  name is read and the script prints a deprecation line for it, once per
  variable per process, including under `--help` and `--quiet`. A `panel`
  worker's line is discarded with the rest of its stderr when it succeeds. `./install.sh --report-legacy-env`
  and the session-start check list every old name still set. The test
  sandbox now drops every retired name, so a machine that still exports one
  cannot leak it into the suite.
- **Data upgrade: the run-counter directory moves.** The install moves
  `~/.agent-toolkit/data/grill/second-opinion-runs/` to
  `~/.agent-toolkit/data/grill/adversarial-review-runs/` (one atomic rename;
  the files inside are untouched), as the second `MOVES` row. While the old
  directory exists, with or without the new one, `review` (except
  `--prompt-only`) and `panel` refuse with a one-line error before any
  backend is called. `detect`, `probe`, `bind-notes` and `check-notes` never
  touch the counters and keep working.
- **Review-health warnings restart from zero.** The timing log's review
  spans now carry `"script": "adversarial_review"`, and the dashboard reads
  only that label; older spans are not counted. A backend's failure-rate
  warning needs 5 fresh review attempts, and its latency warning 20, inside
  the 24-hour window, so a lightly used backend can show no review warning
  for more than a day after the upgrade.
- **Historical records keep their spelling.** Backlog ids, grill file names
  and other stored text that say `second-opinion` name existing records and
  are not rewritten.
  - **Don't roll the code back after the move** without first renaming
    `adversarial-review-runs/` back to `second-opinion-runs/`. Older code
    doesn't see the moved counters, and its next keyed review recreates
    `second-opinion-runs/` beside the new directory. That state refuses every
    review and every install until you merge it by hand.
  - **Roll out between runs.** Before pulling, make sure no critique is in
    flight on the machine: no `second_opinion.py review` or `panel`, no Pi
    `second_opinion` call, no `/second-opinion` or `/review-diff` loop. An
    old process that finishes after the move recreates the old directory.
  - **Per-machine steps, in this order:**
    1. Pull, then **immediately** run the installer explicitly with this
       machine's own harness list (include `codex` wherever Codex is used)
       and profile: the overlay wrapper where one exists, otherwise
       `./install.sh --harness=... --profile=<profile>`. Do this even where
       `agent-toolkit.postMergeInstall=true`: that hook runs `--harness=all`,
       which silently drops any harness whose CLI isn't on the hook's
       `PATH`, passes no `--profile`, always exits 0 (failures go only to
       `.git/post-merge-install.log`) and never fires on `git pull --rebase`.
       Until the install runs, `~/.agent-toolkit/scripts/second_opinion.py`
       dangles and the new script isn't linked, so every critique fails with
       a missing-file error. The data step prints
       `moved adversarial-review-runs ... -> ...`; a re-run prints nothing
       for it.
    2. Confirm the move under the data root the installer used
       (`$AGENT_TOOLKIT_HOME/data/grill` where that is set, otherwise
       `~/.agent-toolkit/data/grill`): `ls -d <root>/second-opinion-runs`
       must fail and, if the old directory existed before the install,
       `ls -d <root>/adversarial-review-runs` must succeed. If the old one is
       still there, the install skipped the data step (a link problem or
       both directories present); its summary says which.
    3. **Before `--check-links`**, confirm none of the old destinations
       survive, dangling links included:
       `~/.agent-toolkit/scripts/second_opinion.py`,
       `~/.agent-toolkit/scripts/gen_second_opinion.py`,
       `~/.claude/commands/second-opinion.md`,
       `~/.copilot/skills/second-opinion/`,
       `~/.config/opencode/commands/second-opinion.md`,
       `~/.config/opencode/skills/second-opinion/`,
       `~/.gemini/antigravity-cli/skills/second-opinion/`,
       `~/.pi/agent/prompts/second-opinion.md`,
       `~/.pi/agent/skills/second-opinion/` and
       `~/.pi/agent/extensions/second-opinion-tool.ts`. Check a leftover's
       target before removing it (the release-6 orphan caveat).
    4. Codex skills are copied, not linked: delete
       `~/.codex/skills/second-opinion/` by hand, then run
       `grep -rni 'second[-_ ]opinion' ~/.codex/skills/`. It must return only
       the "a second opinion" trigger phrase inside
       `adversarial-review/SKILL.md`. Any other hit is a copy the install
       didn't refresh (rerun it with `codex` in the harness list).
    5. Close every Claude Code session, then in `~/.claude/settings.json`
       (a copy-once seed) replace the
       `python3 ~/.agent-toolkit/scripts/second_opinion.py *` allow pattern
       with `adversarial_review.py`. Do the same in
       `~/.config/opencode/opencode.jsonc` where it exists, and there also
       update the `adversary` and `grounded_adversary` agent descriptions,
       which `--audit-live` doesn't check. Don't use
       `settings_seed_drift_check.py fix`; it only adds entries. Verify with
       `python3 ~/.agent-toolkit/scripts/gen_permissions.py --audit-live`.
    6. Rename every `SECOND_OPINION_*` variable in your shell config
       (`~/.zshrc`, `~/.zshrc.local`, a sourced secrets file) to
       `ADVERSARIAL_REVIEW_*`. In a fresh shell,
       `./install.sh --report-legacy-env` must print
       `no legacy environment variables set`.
    7. Run `./install.sh --check-links` with the same `--harness` and
       `--profile` values.
    8. Start fresh Claude Code, Copilot, opencode, agy, Pi and Codex
       sessions.
    9. Run `python3 ~/.agent-toolkit/scripts/rename_transition.py checklist
       second_opinion adversarial_review --release release-8`, then the same
       for `second-opinion adversarial-review` and for
       `SECOND_OPINION ADVERSARIAL_REVIEW`, each once more with
       `--file ~/.claude/settings.json --file ~/.config/opencode/opencode.jsonc`
       (drop the opencode file where none exists). Each run matches one
       literal spelling. Where `~/.claude/CLAUDE.md` is composed from a
       personal overlay, edit the overlay's source.

### release-8: `second_opinion` -> `adversarial_review` checklist

- [x] Defining source file renamed (`second_opinion.py` → `adversarial_review.py`, `gen_second_opinion.py` → `gen_adversarial_review.py`; Pi `second-opinion-tool.ts` → `adversarial-review-tool.ts`)
- [x] Every Python import updated
- [x] `links.toml` destination and manifest entry updated (the script, the generator, the Pi extension, and every harness's skill and command row)
- [x] `install.py` / `install.sh` references updated (`install.py` names the script only through `links.toml` and the shared `MOVES` step; `install.sh` names nothing)
- [x] Workflow files regenerated, per harness, from templates — never hand-edited (`adversarial_review.md.tmpl` via `gen_adversarial_review.py`; every template that calls the script via `gen_skills.py`; the retired `second-opinion` copies were moved, not left behind)
- [x] Generator parameter tables updated (`gen_skills_params.py`, `permission_matrix.py` compiled by `gen_permissions.py`; `gen_interfaces.py` now reads `rename_transition.env` as an env accessor so the script's variables stay listed)
- [x] `INTERFACES.md` regenerated
- [x] `GLOSSARY.md` term added with its first-use definition
- [x] `README.md` references updated
- [x] Tests and fixtures updated; drift checks pass
- [x] Persisted field or value transform written, with a version bump (N/A for content: no store field holds the name as a contract value. The run-counter *directory* moves via `MOVES`, and the timing log's review label switches with no transform; the review-health warnings restart from zero samples)
- [x] Environment variable fallback added with a deprecation warning (16 `LEGACY_ENV` rows, fallback removed after release-9)
- [x] Manual-edit checklist emitted for external instruction files (`rename_transition.py checklist`, three spellings; each machine runs its own scan at rollout, per step 9)
- [x] No undocumented alias left behind, except the env-var fallback window (the old names survive only in the removal-tagged `LEGACY_ENV` rows, the `MOVES` row and the runs-directory guard, the test sandbox's retired-name scrub, the skill's "a second opinion" trigger phrase, and comments citing historical records)

## release-7 — 2026-11-29

- **Clean-break rename 4 (`vitals` → `decision_registry`):** renamed
  `agent-scripts/vitals_promotion.py` → `decision_registry.py` (its `[...]`
  stderr prefix now reads `[decision_registry]`), the Pi extension
  `vitals-promotion-tool.ts` → `decision-registry-tool.ts` (tool
  `vitals_promotion` → `decision_registry`), and the module's own names
  (`VitalsRecord` → `RegistryRecord`, `VitalsSchemaError` →
  `RegistrySchemaError`, `search_vitals` → `search_registry`,
  `load_vitals_file` → `load_registry_file`, the report's
  `dirty_vitals_paths` → `dirty_registry_paths`), with matching updates
  across the `/grill-me` copies for all six harnesses (regenerated from their
  templates), the Claude and opencode permission seeds (via
  `permission_matrix.py`), `links.toml`, `INTERFACES.md`, `GLOSSARY.md`,
  `claude/CORE_INSTRUCTIONS.md`, docs, and tests. Skill names and triggers
  are unchanged. There is no alias.
- **Data upgrade: the store directory moves.** The install moves
  `~/.agent-toolkit/data/grill/vitals/` to
  `~/.agent-toolkit/data/grill/decision_registry/` (one atomic rename; the
  files inside are untouched). This is the first entry in
  `rename_transition.py`'s new `MOVES` table, a sibling of the content
  transforms, run by the same install step under the same lock and link-audit
  precondition, and removed with them. Until the move runs, or while both
  directories exist, every `decision_registry.py` mode refuses with a
  one-line error rather than reading an empty store or starting a second one.
- **No content transform, no renamed environment variables.** The naming
  ledger expected this rename to bring the first persisted-value transform
  (13 stored `vitals` values) and a `VITALS_*` fallback. Measured at release
  time, neither exists. No `VITALS_*` variable is read anywhere, and the 13
  values are prose and ids inside historical grill and backlog records
  (session topics and `source_slug`/`backlog_slug` values). Those name
  existing records, so they keep their spelling. The transform framework's first
  content use moves to a later rename.
  - **Don't roll the code back after the move** without first renaming
    `decision_registry/` back to `vitals/`. Older code doesn't reject the
    moved store; it sees an empty one, and its next `--apply` recreates
    `vitals/`.
  - **Roll out between runs.** A live grill-me or Pi session still holds the
    old script path or tool.
  - **Per-machine steps, in this order:**
    1. Don't run `dev_status_sync.py sync` between machines (it only runs
       when started by hand; nothing schedules it) until **no** machine has a `~/.agent-toolkit/data/grill/vitals` entry left (check
       with `ls -d` on each). Two done backlog items cite
       `grill/vitals/_global.json`, so a sync from a machine that hasn't moved
       yet can recreate `vitals/` beside `decision_registry/`. That state
       refuses every mode and every install until you merge it by hand. Keep
       `decision_registry/`, add any `vitals/` record whose
       (`source_slug`, `source_decision_id`) pair it lacks, remove `vitals/`,
       then re-run `decision_registry.py --apply`.
    2. Run the installer: the overlay wrapper where one exists, otherwise
       `./install.sh --harness=... --profile=<profile>`. A machine with
       `agent-toolkit.postMergeInstall=true` already ran it at the pull. The
       data step prints `moved decision-registry ... -> ...`. A re-run
       prints nothing for it.
    3. **Before `--check-links`**, confirm that
       `~/.agent-toolkit/scripts/vitals_promotion.py` and
       `~/.pi/agent/extensions/vitals-promotion-tool.ts` are gone, dangling
       links included (the release-6 orphan caveat applies: check a
       leftover's target before removing it).
    4. Close every Claude Code session, then in `~/.claude/settings.json`
       (a copy-once seed) replace the two `vitals_promotion.py` allow patterns
       (`~/.agent-toolkit/scripts/...` and `agent-scripts/...`) with
       `decision_registry.py`. Do the same in
       `~/.config/opencode/opencode.jsonc` where it exists. Don't use
       `settings_seed_drift_check.py fix`; it only adds entries. Verify with
       `python3 ~/.agent-toolkit/scripts/gen_permissions.py --audit-live`.
    5. Run `./install.sh --check-links` with the same `--harness` and
       `--profile` values.
    6. Start fresh Claude Code, Copilot, opencode, agy, Pi, and Codex
       sessions.
    7. Run `python3 ~/.agent-toolkit/scripts/rename_transition.py checklist
       vitals decision_registry --release release-7`, then once more with
       `--file ~/.claude/settings.json --file ~/.config/opencode/opencode.jsonc`
       (drop the opencode file where none exists). The scan is
       case-sensitive, so also run it once with `Vitals`.
    8. Once step 1's condition holds on every machine, resume syncing. The two
       done items keep their historical `grill/vitals/_global.json` citation;
       nothing exists at that path any more, so sync has nothing to transfer
       for it. Don't repoint them at `decision_registry/_global.json`: sync
       copies a cited file whole, so that would reopen whole-file copying of
       a live, mutable store between machines. Confirm with
       `dev_status_sync.py sync --dry-run`.

### release-7: `vitals` -> `decision_registry` checklist

- [x] Defining source file renamed (`vitals_promotion.py` → `decision_registry.py`; Pi `vitals-promotion-tool.ts` → `decision-registry-tool.ts`)
- [x] Every Python import updated
- [x] `links.toml` destination and manifest entry updated (two rows: the script and the Pi extension)
- [x] `install.py` / `install.sh` references updated (`install.py`'s data-upgrade step now runs store moves too; `install.sh` names nothing)
- [x] Workflow files regenerated, per harness, from templates — never hand-edited (`grill_me.md.tmpl`, `grill_me_pi_native.md.tmpl`; no skill file is renamed, so no retired copies)
- [x] Generator parameter tables updated (`permission_matrix.py`, compiled by `gen_permissions.py`; contract fingerprints regenerated under the new key)
- [x] `INTERFACES.md` regenerated
- [x] `GLOSSARY.md` term added with its first-use definition
- [x] `README.md` references updated (N/A — `README.md` names neither the script nor the store)
- [x] Tests and fixtures updated; drift checks pass
- [x] Persisted field or value transform written, with a version bump (N/A — no stored field holds the name as a contract value; the 13 measured values are ids and prose in historical records, which keep their spelling. The store *directory* moves instead, via `MOVES`)
- [x] Environment variable fallback added with a deprecation warning (N/A — zero `VITALS_*` variables are read; `VITALS_PROMOTION_PATH` was a TypeScript constant, renamed `DECISION_REGISTRY_PATH`)
- [x] Manual-edit checklist emitted for external instruction files (`rename_transition.py checklist vitals decision_registry --release release-7`; each machine runs its own scan at rollout, per step 7)
- [x] No undocumented alias left behind, except the env-var fallback window (no alias: the old directory name survives only in the removal-tagged `MOVES` row and the CLI's refusal guard)

## release-6 — 2026-11-23

- **Clean-break rename 3 (`herdr_delegate` → `herdr_queue_runner`):** renamed
  `agent-scripts/herdr_delegate.py` → `herdr_queue_runner.py` (its `[...]`
  stderr prefix now reads `[herdr_queue_runner]`), with matching updates
  across the `/swarm` and `/foreman` skills (Claude Code, Copilot), the Pi and
  Copilot `/backlog-item` copies (regenerated from their templates), the
  Claude permission seeds (`claude/settings.json`, `settings.work.json`, via
  `permission_matrix.py`), `links.toml`, `INTERFACES.md`, `GLOSSARY.md`, docs,
  and tests. Skill names and triggers are unchanged. There is no alias. The
  external product name `herdr` and every `HERDR_*` environment variable keep
  their names. This release makes no behavior changes, upgrades no stored
  data (launch-ledger records, swarm state files and worker prompts never
  embed the script path), and renames no environment variables (none exist).
  - **Roll out between runs.** A live `/swarm`, `/foreman` or Pi
    `/backlog-item` session still holds the old path.
  - **Per-machine steps, in this order:**
    1. Run the installer: the overlay wrapper where one exists, otherwise
       `./install.sh --harness=... --profile=<profile>`.
    2. **Before `--check-links`** (this goes ahead of the post-install step
       order in `docs/fork-machine-updates.md`, where `--check-links`
       immediately follows the install): confirm that
       `~/.agent-toolkit/scripts/herdr_delegate.py` is gone, dangling links
       included. Orphan cleanup misses a link it has no creation record for,
       and a survivor fails `--check-links` as `unmanaged`. Before removing a
       leftover, check its target, because the installer deliberately keeps a
       link that another owner repointed.
    3. Close every Claude Code session, since a running session rewrites
       `settings.json` and clobbers the edit. Then, in
       `~/.claude/settings.json` (a copy-once seed that install never
       rewrites), replace
       `Bash(python3 ~/.agent-toolkit/scripts/herdr_delegate.py *)` with
       `Bash(python3 ~/.agent-toolkit/scripts/herdr_queue_runner.py *)`. Do
       not use `settings_seed_drift_check.py fix` for this: it only adds
       entries and leaves the old one behind. The alternative,
       `./install.sh --harness=claude --profile=<profile> --reseed`, replaces
       the whole drifted file. Verify with
       `python3 ~/.agent-toolkit/scripts/gen_permissions.py --audit-live`.
    4. Run `./install.sh --check-links` with the same `--harness` and
       `--profile` values.
    5. List saved foreman handoffs that still name the old script
       (`grep -l herdr_delegate ~/.agent-toolkit/data/foreman/*.md`). Replace
       the name in each before resuming from it. Then start fresh Claude Code,
       Copilot and Pi sessions.
    6. Run `python3 ~/.agent-toolkit/scripts/rename_transition.py checklist
       herdr_delegate herdr_queue_runner
       --release release-6`, then once more with
       `--file ~/.claude/settings.json`. `--file` replaces the default scan
       list, which leaves out `settings.json`.

### release-6: `herdr_delegate` -> `herdr_queue_runner` checklist

- [x] Defining source file renamed (`herdr_delegate.py` → `herdr_queue_runner.py`)
- [x] Every Python import updated
- [x] `links.toml` destination and manifest entry updated (one row)
- [x] `install.py` / `install.sh` references updated (one `install.py` comment; `install.sh` names nothing)
- [x] Workflow files regenerated, per harness, from templates — never hand-edited (`swarm.md.tmpl`, `foreman.md.tmpl`, `backlog_item_pi_native.md.tmpl`; no skill file is renamed, so no retired copies)
- [x] Generator parameter tables updated (`gen_skills_params.py`; `permission_matrix.py`, compiled by `gen_permissions.py`; contract fingerprints, carried over unchanged under the new key)
- [x] `INTERFACES.md` regenerated
- [x] `GLOSSARY.md` term added with its first-use definition
- [x] `README.md` references updated
- [x] Tests and fixtures updated; drift checks pass
- [x] Persisted field or value transform written, with a version bump (N/A — no store holds the name as a value)
- [x] Environment variable fallback added with a deprecation warning (N/A — zero `HERDR_DELEGATE*` variables exist; `HERDR_*` names the external product and is not renamed)
- [x] Manual-edit checklist emitted for external instruction files (`rename_transition.py checklist herdr_delegate herdr_queue_runner --release release-6`, scan result on the release machine: `~/.claude/CLAUDE.md` and `settings.local.json` have no occurrences; the `--file ~/.claude/settings.json` scan finds the one seed allow pattern that step 3 replaces. The other machines run their own scans at rollout, per step 6)
- [x] No undocumented alias left behind, except the env-var fallback window

## release-5 — 2026-11-20

- **Clean-break rename 2 (`refresh_guidance` → `guidance_audit`):** renamed
  `agent-scripts/refresh_guidance.py` → `guidance_audit.py`, the
  `/refresh-guidance` skill → `/guidance-audit` in all six harnesses
  (regenerated from `templates/guidance_audit.md.tmpl`), the auto-discovered
  doc-set config `refresh-guidance.toml` → `guidance-audit.toml`, and the
  default review-state file `refresh-guidance-state.json` →
  `guidance-audit-state.json`, with matching updates across `links.toml`,
  `gen_skills.py`, `INTERFACES.md`, `GLOSSARY.md`, docs, and tests. There is no
  alias and no old-filename fallback: a repo that still carries only
  `refresh-guidance.toml` gets the existing loud "no doc-set specified" error,
  which names the new file. Saying "refresh guidance" still triggers the skill.
  This release makes no behavior changes, upgrades no stored data, and
  renames no environment variables (none exist).
  - **Per-machine order:** pull agent-toolkit and any downstream overlay repo
    that carries a `refresh-guidance.toml` (rename it there in the same
    rollout), then run the installer once. Run the audit only after both pulls.
  - **Per-machine post-install check, before `./install.sh --check-links`:**
    1. Rename any `refresh-guidance.toml` or `refresh-guidance-state.json` left
       at a repo root to `guidance-audit.toml` / `guidance-audit-state.json`.
    2. Delete `~/.codex/skills/refresh-guidance/`. Codex skills are copied,
       not linked, so orphan cleanup never removes them.
    3. Confirm that none of the old destinations survive, dangling links
       included: `~/.agent-toolkit/scripts/refresh_guidance.py`,
       `~/.claude/commands/refresh-guidance.md`,
       `~/.copilot/skills/refresh-guidance/`,
       `~/.config/opencode/commands/refresh-guidance.md`,
       `~/.gemini/antigravity-cli/skills/refresh-guidance/`,
       `~/.pi/agent/prompts/refresh-guidance.md` and
       `~/.pi/agent/skills/refresh-guidance/`. Orphan cleanup misses a link it
       has no creation record for, and a nested skill link whose repo
       directory is gone when the checkout has moved. Remove a confirmed
       leftover by hand. A surviving scripts link otherwise fails
       `--check-links` as `unmanaged`.
    4. Run `rename_transition.py checklist` for both spellings
       (`refresh_guidance guidance_audit` and `refresh-guidance guidance-audit`,
       `--release release-5`), since each run matches one literal spelling.

### release-5: `refresh_guidance` -> `guidance_audit` checklist

- [x] Defining source file renamed (`refresh_guidance.py` → `guidance_audit.py`)
- [x] Every Python import updated
- [x] `links.toml` destination and manifest entry updated (six rows; Pi's skill rides the unchanged `pi/skills` directory row)
- [x] `install.py` / `install.sh` references updated (N/A — neither names the auditor)
- [x] Workflow files regenerated, per harness, from templates — never hand-edited (old copies removed; `gen_skills.py` does not delete retired outputs)
- [x] Generator parameter tables updated (`gen_skills_params.py` `GUIDANCE_AUDIT_PARAMS`, including the Claude `allowed-tools` pattern; `gen_skills.py` registrations; contract fingerprints)
- [x] `INTERFACES.md` regenerated
- [x] `GLOSSARY.md` term added with its first-use definition
- [x] `README.md` references updated
- [x] Tests and fixtures updated; drift checks pass
- [x] Persisted field or value transform written, with a version bump (N/A — the only persisted file is the per-repo review-state file, renamed by hand per the post-install check; none existed on the machines checked)
- [x] Environment variable fallback added with a deprecation warning (N/A — zero `REFRESH_GUIDANCE*` environment variables exist)
- [x] Manual-edit checklist emitted for external instruction files (`rename_transition.py checklist` for both spellings; each machine runs its own scan at rollout, per the post-install check above)
- [x] No undocumented alias left behind, except the env-var fallback window

### Other changes in release-5

- `./install.sh --harness=all` provisions every harness whose CLI is on PATH,
  noting each one it skips; `--force-harness` keeps all six, and
  `--profile=work` leaves out opencode. `all` cannot be mixed with harness
  names.
- An `install.py` run outside a personal-overlay checkout's wrapper, on a
  machine that has one, no longer repoints the global git hooks path or
  records uninstall baselines for the overlay-owned links, and reports those
  deferrals as notes instead of skips, so a clean run exits 0.
- New `githooks/post-merge`: after a merge into `main` that changes what the
  installer links or copies, it reminds you to run
  `./install.sh --harness=all`, or runs it itself in a clone opted in with
  `git config --local agent-toolkit.postMergeInstall true`. Per machine: the
  hook only fires in a clone whose `core.hooksPath` is `githooks`.

- `docs/fork-machine-updates.md` now has the fork-installed machine do the
  per-machine steps of every release it takes, not only the target's: step 1
  lists the releases between the fork's last upstream commit and the target
  and collects each `CHANGELOG.md` section's per-machine steps, steps 4 and 6
  do them before or after the install, and the rollout report records them.
  An agent running it reads the doc from the upstream mirror, since the fork's
  own copy predates the merge.
- `docs/fork-machine-updates.md` step 1 adds a fork impact preview for every
  release: it lists the upstream files the merge modifies, renames or
  deletes and flags each fork-only line that names one, so a fork script
  that depends on a changed upstream module is caught before the merge, not
  only on a rename release. The rollout report gains a matching line.

## release-4 — 2026-11-17

- **Clean-break rename 1 (`depart` → `uninstall`):** renamed `depart.py` →
  `uninstall_state.py`, `depart_exec.py` → `uninstall_exec.py`, `--depart` →
  `--uninstall` (no `--depart` CLI alias; `--depart` now exits 2), the
  confirmation token `DEPART` → `UNINSTALL`, and the transient per-run state
  paths `departure.jsonl` / `departure.lock` → `uninstall.jsonl` /
  `uninstall.lock`, with matching updates across `install.py`,
  `gen_interfaces.py`, `refresh_guidance.py`, `GLOSSARY.md`, `INTERFACES.md`,
  docs, and tests. This release makes no behavior changes and upgrades no stored
  data (`baseline.json` carries no `depart` strings, and zero `DEPART*`
  environment variables exist).
  - **Per-machine pre-install check:** before installing `release-4`, check
    your local state directories (for example `~/.local/state/agent-toolkit/`
    and any downstream overlay repo's state dir under `~/.local/state/`) for
    `departure.jsonl` / `departure.lock`. If found, verify no live process holds
    `departure.lock` and confirm whether `departure.jsonl` is stale residue
    (rather than an in-flight `--depart` run to finish under the old release
    first), show the files to the user, and delete them only after the user
    confirms; never rename them into place.

### release-4: `depart` -> `uninstall` checklist

- [x] Defining source file renamed (`depart.py` → `uninstall_state.py`, `depart_exec.py` → `uninstall_exec.py`)
- [x] Every Python import updated
- [x] `links.toml` destination and manifest entry updated (N/A — repo-root entrypoints have no `links.toml` rows)
- [x] `install.py` / `install.sh` references updated
- [x] Workflow files regenerated, per harness, from templates — never hand-edited (N/A — installer-only, no harness workflow surface)
- [x] Generator parameter tables updated (`gen_interfaces.py` `ROOT_ENTRYPOINTS`)
- [x] `INTERFACES.md` regenerated
- [x] `GLOSSARY.md` term added with its first-use definition
- [x] `README.md` references updated (no `--depart` references in `README.md`)
- [x] Tests and fixtures updated; drift checks pass
- [x] Persisted field or value transform written, with a version bump (N/A — `baseline.json` holds no `depart` strings and `departure.jsonl` is transient per-run state handled by the pre-install check above)
- [x] Environment variable fallback added with a deprecation warning (N/A — zero `DEPART*` environment variables exist)
- [x] Manual-edit checklist emitted for external instruction files (`rename_transition.py checklist depart uninstall --release release-4`; scan result: the only hit was `~/.claude/CLAUDE.md:67` `"departs from the"`, which is ordinary English, so no edit is needed on this machine — the work machine and fedora get their own scan at rollout)
- [x] No undocumented alias left behind, except the env-var fallback window

- `docs/fork-machine-updates.md` can now be run by an agent on the
  fork-installed machine while the user oversees it: a rules section up
  front (stop after every step, no hand edits to toolkit data, exit 75 means
  stop, no rollback after a data upgrade), rename-release steps before and
  after the install (fork-only references to the old name, a dry-run preview
  of data upgrades, the manual-edit checklist run on that machine,
  `--report-legacy-env`), and a fixed-format rollout report for the user to
  carry back to the personal machines.

- `land`'s commit gate now refuses a staged diff that adds any backlog-store
  id string to files that ship in git history (the no-slugs rule, enforced):
  run `dev_status.py slug-check --repo <worktree> [--slug <slug>]` before the
  approval ask — it prints `<file>:<line>: <id>` per finding and the scanned
  staged-diff hash. A genuine non-slug coincidence is overridden per finding
  with `--allow <path>:<line>:<id> <reason>`, each reason recorded to a
  `slug_overrides.jsonl` sidecar (fail-closed: an unrecorded override is
  refused); there is no blanket bypass. Exit codes gate the commit: 0 clean
  or all overridden, 1 findings remain (refused), 2 any error (never read as
  clean). The guard lives in the shared `land` template ahead of the
  approval ask across all six harnesses, and the pi `dev_status` tool gains
  a matching `slug_check` action.

- Backlog items can now carry a contract-derived `acceptance` record (via
  `dev_status.py acceptance-set <slug>` or `add`'s `acceptance` field),
  frozen once work starts so a worker can only append gate criteria, never
  drop or reword acceptance ones. `gate-set` refuses to drop/reword any
  acceptance criterion; `done`/`approve` refuse unless the passed gate covers
  them. When `acceptance.independent_verifier` is set, `gate-pass` requires a
  verifier token — a 0600 file whose path (never its content) is passed via
  `--verifier-token-file` — so a non-worker session holds the verifier role;
  `verifier-check` validates the token, and `contract-touch` reports which
  acceptance contract files a staged/committed/range diff touches. The
  `backlog-item`/`land`/`foreman`/`to-tickets` skills and the pi `dev_status`
  tool (`acceptance_set`/`verifier_check`/`contract_touch` actions) carry the
  matching rules.

- The **foreman** skill (`claude/commands/foreman.md`, `copilot/skills/foreman/SKILL.md`) codifies the manual-scheduling mode used in the 2026-10-14 mvc2 run: one interactive session launches single-item pi workers, watches them, reviews and sends work back, and lands it itself — via two new `herdr_delegate.py` subcommands, `watch` (level-triggered settle watcher) and `answer` (drive a worker's `question` picker by option or free text, verifying before every key), and a `launch --handoff` flag that makes a worker stop after its commit gate and print a `FOREMAN-HANDOFF` line for the foreman to land. The picker parse/match/navigate logic is now a Python twin (`agent-scripts/herdr_picker.py`) of `swarm-picker.ts`, exercised by shared fixtures in `test/fixtures/picker/` read by both suites.
- Rename-transition groundwork for the clean-break renames:
  `agent-scripts/rename_transition.py` (environment-variable fallbacks, the
  `report` and `checklist` commands, and the store-transform framework, all
  shipped with empty tables), `install.sh --report-legacy-env`, a
  session-start line for legacy variables, and a data-upgrade step in a plain
  install that runs registered transforms after a clean link audit. No
  behaviour changes until a rename release registers something. All of it is
  temporary and is deleted after the last rename.
- The remaining layout-cutover guards were removed (`check_not_stale`,
  `StaleLayoutError`, the legacy-pointer aliasing check). `migration_lock`
  stays through the renames, which use it for store transforms.

## release-3 — 2026-10-13 (`e355409`)

Removed the toolkit-home cutover machinery now that every machine is past
Release 2: the Release 0→1 migrator and its tests, the Release 2 pointer-move
command, the legacy-pointer fallback read in `agent_toolkit_paths`, the
retained-legacy-link audit, and the migration-only installer flags
(`--migrate-toolkit-home`, `--move-layout-pointer`, `--json`, and the
migration-id/finalize/rollback flags). The fork-update procedure moved to
`docs/fork-machine-updates.md`. Per machine, a deployed link to the deleted
`retained_legacy_links.py` may be left dangling; `install.sh --check-links`
reports it. Also, delete the dead migration journal directory as described in
the fork-update doc's one-time cleanup section.

## release-2 — 2026-10-09 (`407dd4d`)

Moved the layout pointer out of the legacy Claude data directory into the
toolkit home (`~/.agent-toolkit/data/toolkit_state.json`), with
`install.sh --move-layout-pointer` to move it once per machine. The resolver
read the new pointer first with a legacy fallback for the transition.

## release-1 — 2026-09-24 (`fe52d6f`)

The toolkit-home cutover: runtime data and installed scripts moved from
`~/.claude/` to `~/.agent-toolkit/` (`data/`, `scripts/`, `hooks/`), with a
journaled, resumable migration (`install.sh --migrate-toolkit-home`) and
finalize/rollback commands. The design is summarised in
`docs/migration/migration-pattern.md`.
