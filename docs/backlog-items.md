# Backlog items: names, target repos and worker safety

How `work_tracker.py` decides which repository an item targets and whether a
worker may take it. None of it depends on how the item is named.

## Names

An item's id (its slug) is a unique kebab-case name, 3 to 40 characters.
`add` refuses one that is already in use. Any prefix you put on slugs
(`myapp-fix-login`) is your own naming habit. No code gives it meaning
beyond display: the dashboard clusters items by the slug's first word.

## Target repository

An item's target repository is the one its `related_files` resolve to:

- Each path must be absolute. It is resolved through git
  (`rev-parse --git-common-dir`), so a path inside a worktree names the
  repository it belongs to, and the repository's name is its main checkout's
  directory name. Two clones with the same directory name count as one
  repository. A checkout whose git data lives elsewhere
  (`--separate-git-dir`), and a submodule, do not resolve.
- Planning artifacts under the `decisions` and `plans` domains (`grill-me`
  plans/specs and `data/plans` files) are skipped: they describe the work
  rather than being its target.
- Every remaining path must resolve, and all of them to the same
  repository. No paths left, a path that does not resolve, or paths in two
  repositories means the item has no single target.

`work_tracker.py ready --repo <name-or-path>` lists the ready items targeting
one repository. Bare names match repository directory names; absolute or
path-like values resolve to the main checkout root. Blank or unresolved
path-like values exit nonzero. `--prefix` remains a plain slug-starts-with
filter.

## Worker safety

A worker may take an item only when all of these hold:

1. The item has not opted out (`no_worker`).
2. It has a single target repository, as above.
3. That repository is not listed in `worker_unsafe_repos` (below).

Anything uncertain counts as unsafe. `ready` stamps the result on every
item as `worker_safe` (with `worker_safety_reason` when false), and
`herdr_queue_runner.py launch --slug` refuses an unsafe item. Its
`serial_safe` field is deprecated: it now always equals `worker_safe`.

## Configuration

`<toolkit-root>/data/backlog/config.json` (`~/.agent-toolkit/data/backlog/`
unless `AGENT_TOOLKIT_HOME` is set):

```json
{"worker_unsafe_repos": ["my-harness-config", "day-job-repo"]}
```

List every repository a worker must never edit: the one holding your
harness configuration (a worker would be editing the code it runs) and any
repository with its own policy, such as work repositories. A missing file
means no such repositories. A file that cannot be read or parsed, or whose
`worker_unsafe_repos` is not a list of non-empty names, is an error, never
an empty list.

Two optional keys set this machine's default foreman worker:

```json
{"default_worker_kind": "copilot", "default_worker_model": "mai-code-2-flash"}
```

`herdr_queue_runner.py launch` uses `default_worker_kind` when `--kind` is
omitted, and `pi` when the key is absent. `default_worker_model` fills an
omitted `--model` only when the launch's kind is `default_worker_kind`, so
`--kind pi` on its own never inherits another harness's model. It still goes
through that harness's model preflight. Each key must be a non-empty string,
and a model without a kind is an error. An unknown kind refuses the launch
rather than falling back to `pi`. Every reader of this file shares one
loader, so a malformed value here also stops `ready` and the dashboard's
safety stamps, not just `launch`.

The file is per machine. Nothing syncs it.
