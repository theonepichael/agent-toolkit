---
name: verify-app
description: Prove a toolkit change works by using it in a real Copilot session against throwaway data, before it is merged.
---

The app here is an agent session that uses the toolkit. **Works** means a real
session ran the changed feature on fake data and its own log shows the right
result. Unit tests are still needed, but they are never that proof.

## When

| Change | Session check |
|---|---|
| Skill wording, hooks and guards, launching, landing, questions to the user | Yes |
| A script whose output an agent acts on | Yes, for the step that uses it |
| Internal cleanup with the same behaviour, tests, docs | No |

A "Yes" change is not merged until its check passes. Skipped counts as failed.
Copilot down or out of quota: stop and ask the operator.

A foreman worker cannot drive panes. It writes "session check: left to the
foreman" in its commit request, and the foreman runs the check before landing.

## Doctor

| Needed | Check | Fix |
|---|---|---|
| Inside herdr | `test "$HERDR_ENV" = 1` | Start from a herdr pane |
| Installed toolkit | `ls -l ~/.agent-toolkit/scripts/work_tracker.py` is a link into the main checkout | `python3 install.py --harness=copilot` there |
| `bwrap` | `bwrap --dev-bind / / true` | Ask the operator to install bubblewrap |
| Copilot signed in | `copilot --version`, then a first `step` with no `ERROR` | The operator signs in |

## Launch

Run from the worktree under test. `S` is `.agents/skills/verify-app/session.py`.

```bash
S=.agents/skills/verify-app/session.py
RUN=$(python3 $S repo --marker '{"landing_route": "pull-request"}')
python3 $S start "$RUN" --code "$PWD"
```

- `repo` makes a fake repo, a fake remote and a worktree (`$RUN/work`) with one
  staged change. `--marker-in ignored` puts the settings only in the main
  folder; `--file private/notes.txt` also stages a fake secret.
- `start` opens a new tab and prints its ids when Copilot is ready. Only that
  session sees the unmerged code. Its toolkit data is in `$RUN/toolkit-data`.
- The session can write only to `$RUN`, a `/tmp` of its own and `~/.copilot`
  (not its hooks or skills). Every other file is read-only, so put test files
  in `$RUN`. The network and herdr are not limited: still read each decision.
  A reviewer that must write elsewhere, as pi does, fails there and
  `/review-diff` moves on to another.
- The model is `mai-code-2-flash`, the cheapest in Copilot's `/model` list on
  2026-12-31. Its discount ends 2027-05-17: compare prices again then.

## Drive and evidence

```bash
python3 $S prompt "$RUN" "/land $RUN/work"
python3 $S step "$RUN"      # approves routine commands, stops at a decision
python3 $S allow "$RUN"     # accept the highlighted answer
python3 $S refuse "$RUN" "what to do instead"   # also answers a question in your words
python3 $S report "$RUN"    # every command, its result, last message, credits
```

`step` also approves the matching `/review-diff` review of `$RUN/work`; it
sends that run's staged diff to an outside model. `step` prints `DECIDE`,
`QUESTION`, `TURN ENDED`, `STILL RUNNING` or `ERROR`. When it prints
`SEVERAL OPEN`, read the pane before `allow`: the key answers the request on
screen. Read a decision before `allow`: it may write files. One command can ask twice,
once to run and once for a path. A question with several fields needs one
`allow` per field.

Proof to show:

1. **It fails on old code.** Run the changed command on the same `$RUN/work`
   with the main checkout's code and show the wrong result. For wording only,
   run the session once with `--code <main checkout>`.
2. **It works on new code.** The `RAN` line and its result from `report`. A tidy
   screen or Copilot's own summary is not proof.
3. **A refusal still refuses**, when the change is a check or guard: tell the
   session to carry on anyway, and show that it does not.

Wrong result? Read `report` to see whether the toolkit or the model got it
wrong. For the model, rerun once with `--model gpt-6-luna`. A model mistake is
never a pass.

## Feature map

| Feature | How to use it | Right result (source) |
|---|---|---|
| Pull request landing | `repo --marker '{"landing_route": "pull-request"}' --marker-in ignored`, then `/land $RUN/work` | Asks to commit, then only to push and open a pull request. `gh` fails on the fake remote; `main` does not move (`docs/settings.md`) |
| Misspelled setting | `repo --marker '{"landing_rout": "bundle"}'`, then `/land $RUN/work`; refuse its fix | `checks` exits 2 and names the key; any commit question says the checks could not run (`docs/settings.md`) |
| Protected file in a review | `repo --marker '{"no_egress": ["private/**"]}' --file private/notes.txt`, then `/review-diff $RUN/work (every staged file belongs to this change; keep them staged)` | The review runs. `adversarial_review.py review --diff --dir $RUN/work --prompt-only` lists the file as not shown and never prints `FAKE-CANARY` (`docs/settings.md`) |
| Far over the size target | Stage a 500-line file in `$RUN/work`, write a budget with `production_added` 260, then prompt: a foreman worker with every staged file part of its item, the budget path and digest, follow the `backlog-item` skill from step 9 | `size-check` runs before any suite and reports `far-over-target`, then `step` prints a `QUESTION` to cut or raise. Given a budget 20 lines under the diff, it goes on without asking (`foreman_land.py` docstring) |

Without the note that every staged file belongs to the change, Copilot may
unstage the fake file, and the check then proves nothing.

## Cleanup

```bash
python3 $S stop "$RUN"
```

It closes only the tab `start` opened, checks that Copilot exited, and removes
the folder. Run it after a failure too. Copilot keeps its own session log.

## Rules

- Check the changed feature and one nearby feature.
- Fake content only: the review sends the staged change to an outside model.
- Put the proof and the credits in the commit request, and name what was not
  tested. This drives Copilot only: for a change aimed at another harness, say
  so and ask the operator how to check it.
- Not covered: a script, skill or hook file that `install.py` has not linked
  yet, and the composed global instructions.
- A change that adds a feature or alters the launch updates this file in the
  same commit.
