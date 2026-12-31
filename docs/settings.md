# Settings: what you can change, and when to

You don't need any of these to start. Without them the toolkit asks before it
commits, merges or pushes, and guards your main branch. Add a setting when you
want what its row describes.

To check that the install itself works, run
`python3 ~/.agent-toolkit/scripts/setup_check.py`.

## Which setting do I want?

| You want to... | Set |
|---|---|
| Open pull requests instead of merging on your machine | `landing_route` |
| Answer one question to merge, push and clean up | `landing_route` |
| Run your tests before every landing | `landing_checks` |
| Hide files from outside reviewers | `no_egress` |
| Let agents write notes in an ignored folder of your main checkout | `provenance_roots` |
| Stop workers changing a file without your approval | `frozen_files` |
| Limit how often a worker runs a costly command | `counted_commands` |
| Let the foreman merge a repository, or keep workers out of one | [This machine's settings](#this-machines-settings) |

The last three rows matter only if you use `/foreman`, which hands work to
other agents.

## A repository's settings

Put these in a file named `.guard-rails.json` at the root of the repository. Use
only the keys you need:

```json
{
  "landing_route": "pull-request",
  "no_egress": ["private/**"]
}
```

| Key | What it does | Example value |
|---|---|---|
| `landing_route` | How finished work lands. `separate` asks about merge, then push. `bundle` asks once for merge, push and cleanup. `pull-request` pushes the branch and opens a pull request, and never merges on your machine. Default: `separate`. | `"pull-request"` |
| `landing_checks` | Commands that must pass before work lands. They run at the same time. Each needs a name and a command. | `[{"name": "tests", "command": "npm test"}]` |
| `no_egress` | Files to keep from non-Claude models. A reviewer that opens your repository sees them blank, and a worker can't pass one to a review script or an upload command. [Know its limits](#what-no_egress-does-not-cover). | `["private/**"]` |
| `provenance_roots` | Folders that git ignores where agents may write even while your main checkout is protected. | `["notes"]` |
| `frozen_files` | Files a worker can't change until you or the foreman approve that edit. | `["docs/spec/*.md"]` |
| `counted_commands` | Commands a worker may run only a set number of times. List the first words of each command. The limit is set when the worker starts. | `[["python3", "train.py"]]` |

**Commit the file.** Agents work in a separate copy of your repository, and git
puts only committed files there. If you can't commit it, `landing_route` still
works from an ignored or uncommitted file in your main folder.

**Check your spelling.** A key that isn't in this table is refused, and so is a
file that isn't valid JSON. Landing checks and outside reviews then stop, and
name the problem, until you fix it. To check the key names, run this from the
repository. It also runs your landing checks:

```bash
python3 ~/.agent-toolkit/scripts/foreman_land.py checks --worktree .
```

### What `no_egress` does not cover

- **Changes you are about to commit.** `/review-diff` sends the staged changes to
  the reviewer as text, protected files included. `/backlog-item` runs that
  review by itself. Don't stage a protected file in either.
- **An agent that itself runs on a non-Claude model.** It can read the file like
  any other file in the repository.

## This machine's settings

These live in `~/.agent-toolkit/data/backlog/config.json` and apply to every
repository on this machine. You need them only for `/foreman`.

| Key | What it does | Example value |
|---|---|---|
| `land_allowed_repos` | Repositories the foreman may merge and push. Default: none. | `["my-app"]` |
| `worker_unsafe_repos` | Repositories no worker may touch. | `["day-job-repo"]` |
| `default_worker_kind` | Which agent runs as a worker. Default: `pi`. | `"copilot"` |
| `default_worker_model` | Which model that worker uses. Needs `default_worker_kind`. | `"mai-code-2-flash"` |

Use the name of the repository's main folder. The exact rules are in
[backlog-items.md](backlog-items.md#configuration).

## Other settings

- **Your own rules for every agent:** [personal-instructions.md](personal-instructions.md).
- **Which models review your work:** [adversarial-review-config.md](adversarial-review-config.md).
  The defaults are fine unless a review model doesn't answer.
