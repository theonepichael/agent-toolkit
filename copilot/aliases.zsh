# GitHub Copilot CLI — pre-approves the shared backlog/pending/standup tooling.
# `copilot help permissions` (1.0.128) matches git/gh/npm/cargo/go and similar
# tools by first subcommand: `shell(git log:*)` covers `git log ...`, and `:*`
# matches the command plus anything after it. Only the first subcommand is part
# of the name, so a per-script `python3 <path>` pattern is unsupported (not a
# documented form, not probed); python3 stays broadly pre-approved, so the
# `shell(python3:*)` rule is unchanged.
# RTK: a wrapped `git push` was denied as `rtk` on 12-17, and the 12-18 probe
# saw a bare `git log` with no permission event and `rtk git diff --stat HEAD`
# denied as `rtk`. Command-keyed rules stay unreliable for commands that
# reach the check with an `rtk` prefix; see copilot/CLAUDE_CODE_PARITY.md §8.
alias copilot-work='copilot \
  --allow-tool "shell(python3:*)" \
  --allow-tool "shell(git status)" --allow-tool "shell(git log:*)" \
  --allow-tool "shell(git diff:*)"'

# Copilot checks the resolved target of every path a tool touches. The alias
# above pre-approves python3 but not the paths it reads from
# ~/.agent-toolkit/scripts, so a headless skill run from another cwd stalls on
# a path prompt. Grant the symlink anchor and the checkout its scripts resolve
# into instead of turning path verification off (--allow-all-paths); the
# worker launch keeps that blanket grant because no finite root list covers
# its resolved symlinks (guard_rails.py is its protection layer).
# The zsh body is a single-quoted eval string so bash — README also sources
# the wrapper from ~/.bashrc — parses this file without seeing zsh-only
# syntax; a skipped guard leaves the alias above in place with a zero status.
if [[ -n ${ZSH_VERSION-} ]]; then
  eval '
  () {
    emulate -L zsh
    local anchor user_home link root dirs
    anchor=$HOME/.agent-toolkit
    anchor=${anchor:A}
    user_home=${HOME:A}
    link=$anchor/scripts/work_tracker.py
    dirs=" --add-dir ${(q)anchor}"
    if [[ -L $link && -e $link ]]; then
      root=${link:A:h:h}
      if [[ $root != $anchor && $root != $user_home ]]; then
        dirs+=" --add-dir ${(q)root}"
      fi
    fi
    alias copilot-work="copilot${dirs}${aliases[copilot-work]#copilot}"
  }

  # copilot-foreman [repo ...] [-- copilot-args ...]: start a foreman pane.
  # The foreman skill already grants the shell tool, so what stalls a foreman
  # is path verification and file writes. On top of copilot-work, grant each
  # repo main checkout plus its parent (worktree.py puts worktrees beside the
  # checkout) and writes under the toolkit data dir; edits to repo files and
  # URLs keep prompting. Repos default to the current directory. The marker
  # lets the foreman preflight tell this start from a bare copilot.
  copilot-foreman() {
    emulate -L zsh
    local -a repos passthrough grants
    local repo common main user_home=${HOME:A} anchor=$HOME/.agent-toolkit
    anchor=${anchor:A}
    if (( ${argv[(I)--]} )); then
      repos=("${(@)argv[1,${argv[(i)--]}-1]}")
      passthrough=("${(@)argv[${argv[(i)--]}+1,-1]}")
    else
      repos=("$@")
    fi
    (( $#repos )) || repos=("$PWD")
    local top gitdir parent_granted
    for repo in "${repos[@]}"; do
      top=$(git -C "$repo" rev-parse --show-toplevel 2>/dev/null)
      if (( $? )) || [[ -z $top ]]; then
        print -ru2 -- "copilot-foreman: not a git repository: $repo"
        return 2
      fi
      top=${top:A}
      common=$(git -C "$repo" rev-parse --path-format=absolute --git-common-dir)
      gitdir=$(git -C "$repo" rev-parse --absolute-git-dir)
      if [[ $gitdir == $common ]]; then
        main=$top
      else
        # A linked worktree: its main checkout owns the common git dir.
        main=${common:A:h}
        if [[ $(git -C "$main" rev-parse --absolute-git-dir 2>/dev/null) != $common ]]; then
          print -ru2 -- "copilot-foreman: no main checkout for $repo (git dir $common)"
          return 2
        fi
      fi
      if [[ $main == $user_home || $main == / ]]; then
        print -ru2 -- "copilot-foreman: refusing to grant $main as a repository root"
        return 2
      fi
      grants+=("$main")
      parent_granted=1
      if [[ ${main:h} == $user_home || ${main:h} == / ]]; then
        parent_granted=0
        print -ru2 -- "copilot-foreman: not granting ${main:h} for worktrees of $main; their paths will prompt"
      else
        grants+=("${main:h}")
      fi
      # A worktree the parent grant does not cover gets its own root.
      if [[ $top != $main ]] && { (( ! parent_granted )) || [[ ${top:h} != ${main:h} ]] }; then
        grants+=("$top")
      fi
    done
    local prefix=${aliases[copilot-work]#copilot} granted=" ${aliases[copilot-work]} " dir
    local -a flags
    for dir in "${(u)grants[@]}"; do
      [[ $granted == *" --add-dir ${(q)dir} "* ]] || flags+=(--add-dir "$dir")
    done
    # Worker session logs (events.jsonl), which the foreman reads. Only when
    # present: copilot creates it on first run.
    [[ -d $HOME/.copilot/session-state ]] && flags+=(--add-dir "${HOME:A}/.copilot/session-state")
    flags+=(--allow-tool "write($anchor/data/**)")
    eval "AGENT_TOOLKIT_COPILOT_FOREMAN=1 copilot $prefix ${(j: :)${(q)flags[@]}} ${(j: :)${(q)passthrough[@]}}"
  }
  '
fi
