# Getting started with GitHub Copilot CLI

By the end of this page, Copilot has made one small change that you chose, in a
repository of yours, and you have approved each step. Your code doesn't change
before step 6.

## 1. What you need

- **Copilot CLI 1.0.128 or newer**, signed in. Check with `copilot --version`;
  update with `copilot update`.
- **Python 3.12 or newer.** Check with `python3 --version`. The Python that comes
  with Apple's command line tools is older.
- **Git**, and a repository you work in.
- **GitHub CLI**, signed in with `gh auth login`, if your team uses pull requests.

## 2. Install

Clone the toolkit. If your organization has its own copy, use that address.

```bash
git clone https://github.com/theonepichael/agent-toolkit.git ~/Workspace/agent-toolkit/agent-toolkit
cd ~/Workspace/agent-toolkit/agent-toolkit
./install.sh --profile=work --harness=copilot
```

You should see `✓ all steps completed` near the end. If you see
`step(s) DID NOT run`, each one is listed below that line with its reason.

Then add this line to `~/.zshrc`, or to `~/.bashrc` if you use bash:

```bash
[[ -f "$HOME/.agent-tools.zsh" ]] && source "$HOME/.agent-tools.zsh"
```

## 3. Check the setup

Open a **new** terminal and run:

```bash
python3 ~/.agent-toolkit/scripts/setup_check.py
```

You should see:

```text
✓ Python: python3 is 3.12 or newer
✓ GitHub Copilot: set up
✓ Links: all correct
✓ Guard for GitHub Copilot: registered, and refuses what it should
✓ Copilot version: 1.0.128
✓ copilot-work: is defined in a new terminal
· Review models: not called. To test them (uses your model quota), add --models

You're set. In a terminal, go to one of your own repositories.
  Start `copilot-work`, then type: /dashboard
```

It also names this page, so you can find it again.

If a line starts with `✗` or `⚠`, do what the `fix:` line below it says, then run
the check again.

## 4. Save one small task

Think of one small thing you've been meaning to change in a repository you work
in: a confusing error message, a missing test, an outdated paragraph. Pick
something you could check yourself in a minute.

Go to that repository and start Copilot:

```bash
cd ~/path/to/your/repo
copilot-work
```

Copilot asks whether you trust the files in this folder. Choose **Yes**. If it
says `Please use /login`, type `/login` and follow the steps.

Now tell it your task, in your own words. For example:

```text
Add a backlog item: the error for a missing config file doesn't say which file.
```

**Nothing comes to mind?** Type this, then add the suggestion you like, or none:

```text
Look through this repository and suggest three small improvements. Change nothing.
```

Check a suggestion before you add it. Copilot can be wrong about what needs
changing.

Copilot may read some code first. Then it asks to save the task, sometimes by
showing a long command to run. The command only adds the task to your list, so
choose **Yes**. The backlog is a to-do list on your own computer. It isn't in your
repository, and nobody else sees it.

**If a box says `more lines below`,** press the space bar until you reach the end.
Enter does nothing before that.

## 5. See your list

```text
/dashboard
```

You should see your task and its name under `READY`. If it isn't there, ask
Copilot to add it again.

## 6. Let Copilot do it

Type `/backlog-item` and the name from your list:

```text
/backlog-item your-task-name
```

Copilot works on its own and stops when it needs you. What it asks depends on the
task. These are the usual stops:

| Copilot asks | What to answer |
|---|---|
| To use a new folder named after your repository and the task | **Yes, and remember these paths for this session**. This is a separate copy of your repository, so your own folder stays as it is; `copilot-worktrees` below avoids this box. |
| To change a file, with the change shown | **Yes** if it looks right. If not, choose **No** and say what to do instead. |
| To run a command, such as your tests | **Yes** if you would run it yourself. |
| To save its plan under `~/.agent-toolkit` | **Yes, and remember**. The plan stays on your computer, outside your repository. |
| The same thing twice | The first box is about the folder, the second about the command. Answer both. |
| A question about the task | Answer it, or ask what it recommends. |
| To commit | Read the change. **Yes** commits it on a separate branch. Nothing is merged or pushed yet. |
| To merge, or to push | Read the merge paragraph below first. |

**If the folder questions get in the way**, start Copilot with
`copilot-worktrees` instead of `copilot-work`. It can then reach the separate
copies without asking, but also every other folder next to your repository.
It still asks before it changes a file. It needs zsh, and it can't help with a
repository that sits directly in your home folder.

**Yes** to the merge question merges the change into your main branch. Copilot
then asks separately whether to push it. **Yes** is already highlighted, so don't
press Enter out of habit. Choose it only in a repository where you push to main
directly. Copilot then marks the task as done.

If your team uses pull requests, choose **No** to the merge. Nothing is merged
or pushed. Then type:

```text
Don't merge. Push the branch and open a pull request.
```

This needs the GitHub CLI. If Copilot says `gh` is not signed in, run
`gh auth login` in another terminal, then ask it to open the pull request again.

The task stays in progress until your team merges the pull request. Then type:

```text
The pull request is merged. Update main, clean up, and close the backlog item.
```

To be asked the right question every time, put this in `.guard-rails.json` at the
root of your repository:

```json
{"landing_route": "pull-request"}
```

Copilot then asks once, to push the branch and open the pull request. Use
`"bundle"` instead to be asked once to merge, push and clean up.

Commit the file to share the setting with your team. To keep it to yourself, leave
it uncommitted or ignored in your main folder; it works there too.
[settings.md](settings.md) lists the other settings and when you would want them.

You can stop at any question by choosing **No**. Your own folder changes only
when you approve the merge.

**On a Mac, code review falls back to a same-model reviewer.** A Mac has no
sandbox for a second model to read code in, so the review-diff step uses a
fresh same-model reviewer instead of another model; text-only reviews still
run, and a plan critique refuses unless you run it with `--text-only`.
`setup_check.py` says so on a Mac.

## 7. What will feel weird

- **Your files don't change while Copilot works.** The work happens in the
  separate copy, next to your repository. It is removed after the merge.
- **Copilot is sometimes refused.** You may see `Denied by preToolUse hook`. That
  is a safety check, for example against editing your main folder while an item is
  in progress. Copilot reads the reason and tries another way. You do nothing.
- **It asks a lot.** Expect ten or more boxes for one small task. Most are about
  reading a folder or running a check. Commit, merge and push always need your yes.
- **It takes longer than asking for the change directly.** Copilot plans, tests
  and gets the change reviewed first. That is worth it for work you would want
  reviewed anyway, not for a quick question.
- **It uses Copilot credits.** One small tested change, with its review, used about
  15 in our trial. A documentation change used about 4.

## 8. Next

If you only remember one thing: say "add a backlog item for that" when you
notice something, and `/backlog-item` when you want it done.

Use only `/dashboard` and `/backlog-item` for the first week. After that:

- [Backlog items](backlog-items.md): what an item holds.
- [Review models](adversarial-review-config.md): choose which models review your
  changes.
- [README](../README.md): the other harnesses, options and settings.
