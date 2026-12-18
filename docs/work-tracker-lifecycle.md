# work_tracker.py lifecycle mechanics

The how-to for `work_tracker.py`'s lifecycle commands, moved out of the shared
instructions (`claude/CORE_INSTRUCTIONS.md`) so it loads only when an agent is
about to run one. The triggers and the safety rules stay in the shared
instructions; this file holds the mechanics. The script enforces most of
these rules itself and refuses with a message that says what to do.

## Pending items

```bash
python3 ~/.agent-toolkit/scripts/work_tracker.py pending add '{"id": "<slug>", "description": "<what you are waiting on>", "kind": "<email|chat|approval>", "source_ref": {...}, "context": "<why>", "next_steps": ["..."], "sent_at": "<YYYY-MM-DD, optional>", "due": "<YYYY-MM-DD, optional>"}'
```

The dashboard counts the wait from `sent_at`, so record it: pass it on
`pending add` when the ask has already gone out, otherwise patch it in with
`pending update` right after the send (`{"sent_at": "<YYYY-MM-DD>"}`). Set
`due` when the item has a date to act by; the dashboard then counts down to
it instead. An item with neither shows only its creation age, not a wait.
`null` on `pending update` clears either field.

```bash
python3 ~/.agent-toolkit/scripts/work_tracker.py pending update <slug|N> '{"status": "reply_received"}'
python3 ~/.agent-toolkit/scripts/work_tracker.py pending update <slug|N> '{"status": "resolved", "outcome": "<what happened>"}'
```

## Recording blocker relationships at add-time

`add` and `pending add` print one or more reminder lines to stderr after a
successful add: a blocker-relationship reminder when other READY or IN
PROGRESS items exist — the default compact confirmation does not list those
items, so run `render` (or pass `--full` to the add) to see them — and,
separately, an out-of-scope reminder when any rejected concept is on file
(see "Out-of-scope commands" below, and "Proactive capture: rejected ideas"
in the shared instructions). Read the blocker-relevant
items and judge, semantically, whether any listed item has a blocker
relationship with the one just added, in either direction.

**Use `block`, not `update`, to record it.** `update`'s `blocked_by` patch
is a raw replacement (`item.update(patch)`) with no existence check and no
cycle detection — it would silently clobber anything already set and skip
`cmd_add`'s own validation. `block <id> <blocker>` is additive, validated,
and duplicate/cycle-safe:

- An existing item should block the new one:
  `python3 ~/.agent-toolkit/scripts/work_tracker.py block <new-slug> <existing-slug>`
- The new item should block an existing one:
  `python3 ~/.agent-toolkit/scripts/work_tracker.py block <existing-slug> <new-slug>`

(`block`'s arguments are `<id> <blocker>` — the item being blocked comes
first, the blocker second.)

**After `pending add`, only one direction is possible** — pending items
have no `blocked_by` field of their own, only `blocking`, and there's no
`pending block` command, so this has to go through `pending update`
directly. `pending update`'s patch is also a raw replacement (same clobber
risk as `update` above), so check the item's current `blocking` first and
include it in the patch:

```bash
python3 ~/.agent-toolkit/scripts/work_tracker.py show <new-slug>
python3 ~/.agent-toolkit/scripts/work_tracker.py pending update <new-slug> '{"blocking": ["<existing-slug>", ...already-present entries...]}'
```

If nothing looks related, do nothing — this is a judgment call per add, not
a mandatory link.

## Out-of-scope commands

```bash
python3 ~/.agent-toolkit/scripts/work_tracker.py out-of-scope add <concept-slug> --reason-file <path> [--related-item <backlog-slug>]
python3 ~/.agent-toolkit/scripts/work_tracker.py out-of-scope list
python3 ~/.agent-toolkit/scripts/work_tracker.py out-of-scope show <concept-slug>
python3 ~/.agent-toolkit/scripts/work_tracker.py out-of-scope link <concept-slug> <backlog-slug>
python3 ~/.agent-toolkit/scripts/work_tracker.py out-of-scope unlink <concept-slug> <backlog-slug>
python3 ~/.agent-toolkit/scripts/work_tracker.py out-of-scope remove <concept-slug>
```

`out-of-scope` is unrelated to `reject <id> <feedback>` below — `reject`
sends an in-review backlog item back for rework; `out-of-scope` records an
idea declined outright, independent of any single item's review cycle.
A past rejection never blocks the user's current explicit request — if one
matches, flag the conflict, ask whether they intend to revisit the earlier
decision, and continue with the current request.

## Updating, starting, completing

To update, start, or complete an item — pass the integer directly to the script.
**Do not look up the slug in your context; the script resolves numbers internally.**

```bash
python3 ~/.agent-toolkit/scripts/work_tracker.py start <slug|N>
python3 ~/.agent-toolkit/scripts/work_tracker.py done <slug|N>
python3 ~/.agent-toolkit/scripts/work_tracker.py reopen <slug|N>
python3 ~/.agent-toolkit/scripts/work_tracker.py update <slug|N> '{"field": "value"}'
python3 ~/.agent-toolkit/scripts/work_tracker.py show <slug|N>
```

Once work is ready for review, submit it and let the review/approve/reject
cycle replace a direct `done`:

```bash
python3 ~/.agent-toolkit/scripts/work_tracker.py review <slug|N>
python3 ~/.agent-toolkit/scripts/work_tracker.py approve <slug|N>
python3 ~/.agent-toolkit/scripts/work_tracker.py reject <slug|N> "<feedback>"
```

## Numeric ids and `--if-rev`

When passing a numeric position (not a slug) to `start`/`done`/`obe`/`reopen`/
`update`/`block`/`unblock`/`pending update`/`review`/`approve`/`reject`/`run`/
`gate-set`/`gate-pass`/`remove`/`rename` (rename's numeric position is its
`old_slug` argument), fetch the current rev first —
the `item-map:` line of `render` (or `# rev=N` of `list`/`show`) output — in the
same tool-call step immediately before the mutating call, and pass it as
`--if-rev <N>`. This pre-mutation `render` must run **without**
`WORK_TRACKER_AGENT` — the item-map is the whole point of this step, and the
mutating call's default compact confirmation does not carry it. This call's
output was never meant to be shown to the user anyway. The script refuses (no write) if `--if-rev` is
missing or stale on a numeric call, so this is guidance for the fast path,
not the safety net — a numeric call that omits it fails loudly with a fresh
render printed for retry, it never silently mutates the wrong item.
Slug-based calls are exempt and need nothing extra — except
`acceptance-set`, which requires `--if-rev` even for a slug (`show` prints
its `# rev=N` line on stderr, so capture `2>&1` when reading it).

## The review cycle

When work is ready, submit it with `review`; once a reviewer approves it (or
you're working solo and are confident it's ready), use `approve` to mark it
done. `done` alone now refuses on an in-review item — go through the review
cycle (`approve` to complete, `reject <feedback>` to send back). Patching
`status` directly is refused by `update` outright now (as is `claimed_by`):
every lifecycle move goes through the command for its edge — `start`,
`review`, `approve`, `reject`, `done`, `obe`, or `reopen` (in-progress,
done, or obe → open, releasing the claim and invalidating a passed gate).

## Overtaken by events (OBE)

An open item whose need went away without the item doing the work —
something else delivered it, or its premise is gone — is closed with `obe`,
not pushed through `done` (which records shipped work) or deleted with
`remove` (which loses the record). It differs from an out-of-scope record
too: out-of-scope means the need still exists and was deliberately declined;
OBE means the need itself is gone.

```bash
python3 ~/.agent-toolkit/scripts/work_tracker.py obe <slug|N> --reason-file <path> [--superseded-by <ref>]
```

Pass `--superseded-by` (an item slug, commit, PR, or release) when something
else delivered the need. Write the reason to a scratch file, per the Shell
Command Safety section. `obe` only closes `open` items, and refuses while any
open, in-progress, or in-review item still lists it in `blocked_by` — OBE
those dependents first, or `unblock` the ones that stand on their own. Like
out-of-scope records, propose OBE with concrete evidence (a commit, an item,
a missing path, a removed dependency) and run it only once the user confirms
that item. Never use it to close an item whose work stalled or whose gate
failed: that item needs `reopen` or rework. `reopen` undoes a wrong close.
To sweep the backlog for OBE candidates, use the `obe-triage` skill.

If `approve`/`done` runs from the item's own slug-named worktree and that
worktree's HEAD isn't confirmed merged into the default branch, both print an
advisory warning (completion still succeeds — this is a flag, not a guard).
Don't skip the merge step just because the command didn't stop you.

## Gates and acceptance

An item whose implementation plan had judgment-call steps may also carry a
`gate` (set via `gate-set` when the plan was classified — see backlog-item.md
step 5). Both `done` and `approve` refuse when `gate.required` is true and
`gate.passed_at` isn't set — `show <id>` to see the unmet criteria, verify each
against the actual work (never reflexively), then `gate-pass <id>` with a
coverage payload citing evidence per criterion (`run <id> -- <command>`
records an executed command; `"manual:<note>"` covers genuinely-manual
checks) and retry. A bare `gate-pass` without coverage is refused.
`gate` can't be set via a raw `update` patch — always `gate-set`/`gate-pass`.

An item may also carry an `acceptance` record — contract-derived criteria
set before any work via `acceptance-set <id>` (or `add`), frozen once work
starts. On such an item `gate-set` must include every acceptance criterion
verbatim (it refuses to drop or reword any — workers can only append), and
`done`/`approve` refuse unless the passed gate covers them. When
`acceptance.independent_verifier` is true, `gate-pass` additionally requires
`--verifier-token-file <path>` (or `WORK_TRACKER_VERIFIER_TOKEN_FILE`) whose
content hashes to the item's stored token: the verifier role is holding that
0600 token file, whose path `acceptance-set` prints (never the token). A
session that did not itself work the item is the verifier; a worker never
gate-passes its own acceptance. Keep the token path private;
`verifier-check <id> --verifier-token-file <path>` exits 0 only for the
matching token. `start` moving an open item that has no acceptance criteria
into `in-progress` warns on stderr, since adding acceptance after that needs
the operator to run `acceptance-set --operator-override`.

## Confirmation lines

By default, with or without `WORK_TRACKER_AGENT`, mutating commands (`start`,
`done`, `obe`, `reopen`, `update`, `review`, `approve`, `reject`, `add`,
`acceptance-set`, `pending *`, `block`, `unblock`, `gate-*`, `rename`,
`remove`, `prune`, `backfill-gate`, `archive`) emit a single structured
confirmation line on stdout: `[<cmd>] slug=<slug> status=<status> rev=<rev>
[ref=<ref>] detail="<detail>"`. Pass `--full` (or `--no-compact`) for the
full output instead (the dashboard for item commands; `archive` prints its
summary). `render` and the other read commands are unchanged;
`WORK_TRACKER_AGENT=1` still suppresses the `item-map:` line and, in compact
output, agent-facing reminders/notices. Because the harness tool runner
displays stdout directly to the user, do not copy or narrate the confirmation
back. Verify against misresolution by checking that `slug`, `ref` (if numeric),
and `detail` match the item intended; if they don't, revert (`reopen <slug>`
or similar) and ask. For bulk commands (`prune`, `backfill-gate`, `archive`),
verify the counts in `detail` — their count-form `slug` is not an item to
reopen.

## Exit code 75

Exit code 75 from any toolkit script (`work_tracker.py`, `grill.py`,
`adversarial_review.py`, `to_tickets_runner.py`, `decision_registry.py`, ...)
means the machine-wide migration lock refused the write — nothing was
written. The footer's last line names the case: `reason=migration-lock` means a
toolkit-home migration holds it exclusively — report it and rerun once it
ends; `reason=lock-unusable` means the lock file cannot be opened or locked —
report it and stop, since waiting will not fix it, and never delete or edit the
lock. Never work around the refusal — no hand-edits to the stores, no retry
loop.

## What `start` enforces

`work_tracker.py start` now enforces part of this itself, as a backstop: it
refuses to run from a main/master checkout of a git repository (exit 1,
with a message telling you to create a worktree first), unless you pass
`--allow-main`/`--no-worktree-check`. It also stamps a `claimed_by` marker
(harness, machine id, PID, timestamps) on the item and refuses `start` if
another live session already holds an active claim — pass `--force`/`-f`
to take over. A dead process or an expired claim (idle past
`WORK_TRACKER_CLAIM_TTL_SECONDS`, default 2 hours) is taken over automatically,
no `--force` needed. `--claimed-by <harness>` overrides the auto-detected
harness name if it's ever wrong. The claim clears itself when the item
leaves `in-progress`. The dashboard's IN PROGRESS section shows the
claiming harness in brackets, e.g. `[claude]`.
