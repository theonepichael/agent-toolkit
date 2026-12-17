# Permission compiler (`gen_permissions.py`)

## Boundary / responsibility

`agent-scripts/permission_matrix.py` is the one hand-edited source of the
bash allow / ask / deny policy for every harness's global seed.
`agent-scripts/gen_permissions.py` compiles it into:

- `claude/settings.json` and `claude/settings.work.json`, in the
  `permissions.allow` / `ask` / `deny` lists only;
- `opencode/opencode.jsonc`, in `permission.bash` only (`external_directory`
  is still hand-authored);
- `pi/extensions/permission-gate.ts`, between the
  `// <permission-matrix:begin>` and `// <permission-matrix:end>` anchors;
- `codex/rules/agent-toolkit.rules`, whole — the Codex seed, written on every
  install as `~/.codex/rules/agent-toolkit.rules`.

Before it existed, these lists were kept by hand and drifted apart. Claude
had 3 allows where opencode had 86, and only Claude had the
`work_tracker.py prune` deny.

## Key interfaces

- **Neutral grammar.**
  - `*` matches any text.
  - A trailing ` *` that is the only wildcard also matches the bare
    command.
  - `<dir>` matches one whitespace-free argument, and is legal only after a
    leading `git -C `.
  - `?` and the legacy `:*` are rejected.
- **Neutral semantics.**
  - Commands are judged per segment, and deny beats ask beats allow.
  - Allow rules match from the start of a segment.
  - Ask and deny rules also match after any whitespace, so they hold behind
    `FOO=1 …` or `nice -n 5 …`.
- **Exceptions.** An exception only removes ALLOW rules from one target,
  and must carry a written reason (`validate()` rejects one under 20
  characters):
  - `PatternException` removes one named pattern. Pi uses it for the
    scripts that have native Pi tools.
  - `TokenException` applies when a target cannot express a token. It drops
    `<dir>` allows on Claude and opencode, whose only wildcard spans
    spaces.
- **Emitters.**
  - Claude gets `Bash(…)` rules, relying on its deny > ask > allow
    precedence.
  - opencode gets `"*": "ask"`, then allows, then asks, then denies, since
    the last match wins.
  - Codex gets exact argv prefixes, since its pattern elements are literals
    (or unions of literals) and the most restrictive of the matching rules
    wins (`forbidden > prompt > allow`).
  - Pi gets string arrays in neutral syntax, compiled by `patternToRegExp`.
  - Ask and deny rules are emitted twice for the glob targets: bare and
    behind a leading `* `.
- **Codex's translation is lossy in the safe direction.** `codex_tokens()`
  returns `None` for a pattern Codex cannot spell — a `<dir>` token, a
  wildcard inside a token, or a bare literal, whose prefix would grant
  trailing arguments (`git branch` → `git branch -D x`, `env` → any command).
  A `None` allow is dropped (Codex prompts), a `None` deny raises. A fence
  (ask/deny) that shadows an allow keeps it only when the emitter can re-emit
  the gate; an unrepresentable fence (`git checkout -b * -*f*`,
  `git worktree add*-B*`, any `<dir>` gate — which can land on a literal
  `git -C repo …` allow) drops the allow instead, including when it would
  start at a wrapped allow's boundary. Neutral ask/deny rules match after any
  whitespace, so every representable gate gets the rule for the alignment it
  can gate: one that runs off the allow's end (`WORK_TRACKER_AGENT=1 python3 …
  prune`) or one that ends inside it. Those wrapper rules are inert in
  0.174.0 (a command with an assignment prefix is not split by Codex, so it
  prompts before any rule applies); they are emitted so the argv-level policy
  stays complete, and so a Codex that starts splitting assignments cannot open
  the gap. A fence that only appears after a *repeated* command word
  (`sort sort -o out`) has no spelling at all — the one residual.
- **Codex's live copy differs from the tracked seed by one substitution.**
  `expand_codex_paths()` rewrites each `"~/…"` literal to the seeding
  machine's home, because a command containing shell expansion is not split
  by Codex and can never match a rule (probed 0.174.0, alongside: every
  `.rules` file in `~/.codex/rules/` loads, a symlinked one is silently
  ignored, and TUI approvals append to `default.rules`). `--audit-live`
  therefore compares against the expanded text, and reports a symlinked live
  file as invalid drift rather than a match.
- **CLI.**
  - Running it with no flags rewrites the targets, each by an atomic
    replace after a fresh read.
  - `--check` exits 1 on drift, and is run by `githooks/pre-commit` and by
    the test suite.
  - `--stdout` prints the rendered targets and writes nothing.
  - `--audit-live` is a read-only seed-to-live comparison for
    `~/.claude/settings.json` (or the work seed, by profile marker),
    `~/.config/opencode/opencode.jsonc` and
    `~/.codex/rules/agent-toolkit.rules`. It never touches
    `~/.claude/settings.local.json`, and it never parses Codex's Starlark beyond
    counting `prefix_rule(` calls: equality is the judgement, and an
    unreadable or symlinked live file is drift.
  - Exit 2 means an invalid matrix or an unreadable target.
- **Matchers.** `claude_verdict` and `opencode_verdict` model the
  documented and binary-verified matching. They back the shared corpus in
  `test/fixtures/permission_corpus.json`, which Pi's real `classify()` also
  runs. They are regression checks for the emitters; they do not prove the
  real harnesses' behavior.
- **Two-key review.** `test/test_install.py::_APPROVED_BASH_PATTERNS` is a
  hand-kept copy of the shared ALLOW set. A policy change edits both.

## Explicit non-goals

- The repo-local `.claude/settings.json` is not generated. Codex's
  `~/.codex/rules/default.rules` is not generated either — that file is
  Codex's own, holding the approvals its TUI records; only
  `agent-toolkit.rules` beside it is ours.
- Neutral ask/deny rules that fire behind a wrapper Codex cannot see (`nice
  -n 5 …`, `timeout 60 …`) and commands Codex refuses to split (an
  assignment, `~`, a substitution, a redirection, a wildcard) fall back to a
  prompt. A prefix model cannot express "matches later in this command", so
  a fence that only appears after a duplicated command word
  (`sort sort -o out`) is not enforced either.
- `~/.claude/settings.local.json` is never read or written.
- Live configs are not rewritten wholesale. `settings_seed_drift_check.py
  fix` adds seed rules to live (allows go right after opencode's catch-all;
  deny and ask merge as a union). It removes only the curated allowlist
  bypasses `check` reports (patterns allowed live but absent from the seed),
  and never reorders the surviving live rules, so `--audit-live` reports
  what still needs pruning by hand.

## Concurrency

Never run `gen_permissions.py` and `gen_hooks.py` at the same time. Both
rewrite `claude/settings*.json` whole: `gen_hooks.py` owns `hooks`, this one
owns `permissions`, and `gen_hooks.py` writes the snapshot it read. Run
serially, in either order, each leaves the other's `--check` green (tested).
No lock is shared between them, by decision.

The one-owner rule in `scripts/check_toolkit_paths.py generators` is per
file, so `claude/settings*.json` stay on the `gen_hooks.py` row.
