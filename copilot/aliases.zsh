# GitHub Copilot CLI — pre-approves the toolkit scripts used by Copilot skills
# through the fixed allowlist in copilot_work_python.py. CLI 1.0.128 does not
# match Python script paths; the 12-21 probe confirmed such a rule prompts.
# The custom executable is allowlisted by bare command name; shell/agent-tools.zsh
# adds ~/.agent-toolkit/scripts to PATH so plain `copilot` finds it too, and
# `copilot-work` also prepends it defensively for shells that do not source
# agent-tools.zsh. Direct python3 stays gated by this alias's own --allow-tool
# grants. Note two real limits:
# (1) copilot-work-python refuses `work_tracker.py run`,
# `work_tracker.py worktree`, `foreman_land.py land`,
# `foreman_land.py mutants`, and `foreman_land.py checks` because they execute
# caller-supplied commands or code or repository bootstrap scripts; run them
# directly when needed;
# (2) a user-typed `/<name>` Copilot skill declaring `allowed-tools: shell`
# turned off shell prompts in the 2026-12-21 probe; the generated skills now
# declare `allowed-tools: shell(copilot-work-python:*)` so they grant only the
# launcher, while `foreman` keeps `allowed-tools: shell` for copilot-foreman
# suites, evidence commands and herdr calls (see
# copilot/CLAUDE_CODE_PARITY.md §1 and §8).
# Git grants use the CLI's first-subcommand matching, e.g. shell(git log:*).
# RTK: a wrapped `git push` was denied as `rtk` on 12-17, and the 12-18 probe
# saw a bare `git log` with no permission event and `rtk git diff --stat HEAD`
# denied as `rtk`. Command-keyed rules stay unreliable for commands that
# reach the check with an `rtk` prefix; see copilot/CLAUDE_CODE_PARITY.md §8.
alias copilot-work='PATH="$HOME/.agent-toolkit/scripts:$PATH" copilot \
  --allow-tool "shell(copilot-work-python:*)" \
  --allow-tool "shell(git status)" --allow-tool "shell(git log:*)" \
  --allow-tool "shell(git diff:*)"'

# Copilot checks the resolved target of every path a tool touches. The wrapper
# grant does not grant paths it reads from ~/.agent-toolkit/scripts, so a
# headless skill run from another cwd can still prompt. Grant the symlink
# anchor and the checkout its scripts resolve into instead of turning path
# verification off (--allow-all-paths); the worker launch keeps that blanket
# grant because no finite root list covers its resolved symlinks
# (guard_rails.py is its protection layer).
# The zsh body is a single-quoted eval string so bash — README also sources
# the wrapper from ~/.bashrc — parses this file without seeing zsh-only
# syntax; a skipped guard leaves the alias above in place with a zero status.
if [[ -n ${ZSH_VERSION-} ]]; then
  eval '
  () {
    emulate -L zsh
    local anchor user_home link root dirs alias_tail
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
    alias_tail=${aliases[copilot-work]#* copilot}
    alias copilot-work="PATH=${(q)anchor}/scripts:\$PATH copilot${dirs}${alias_tail}"
  }

  # Shared repository rules for copilot-foreman and copilot-worktrees.
  # $1 is the calling command name for diagnostics; the rest is
  # [repo ...] [-- copilot-args ...], with repositories defaulting to the
  # current directory. Each repository grants its main checkout plus the parent
  # folder that holds its worktrees (worktree.py puts them beside the checkout),
  # never $HOME or /; a linked worktree resolves to its main checkout. Leaves
  # the --add-dir words and the trailing copilot arguments in the arrays
  # `flags` and `passthrough`, which the caller declares.
  _copilot-worktree-flags() {
    emulate -L zsh
    local name=$1
    shift
    local -a repos grants
    local repo common main user_home=${HOME:A} top gitdir parent_granted
    if (( ${argv[(I)--]} )); then
      repos=("${(@)argv[1,${argv[(i)--]}-1]}")
      passthrough=("${(@)argv[${argv[(i)--]}+1,-1]}")
    else
      repos=("$@")
    fi
    (( $#repos )) || repos=("$PWD")
    for repo in "${repos[@]}"; do
      top=$(git -C "$repo" rev-parse --show-toplevel 2>/dev/null)
      if (( $? )) || [[ -z $top ]]; then
        print -ru2 -- "$name: not a git repository: $repo"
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
          print -ru2 -- "$name: no main checkout for $repo (git dir $common)"
          return 2
        fi
      fi
      if [[ $main == $user_home || $main == / ]]; then
        print -ru2 -- "$name: refusing to grant $main as a repository root"
        return 2
      fi
      grants+=("$main")
      parent_granted=1
      if [[ ${main:h} == $user_home || ${main:h} == / ]]; then
        parent_granted=0
        print -ru2 -- "$name: not granting ${main:h} for worktrees of $main; their paths will prompt"
      else
        grants+=("${main:h}")
      fi
      # A worktree the parent grant does not cover gets its own root.
      if [[ $top != $main ]] && { (( ! parent_granted )) || [[ ${top:h} != ${main:h} ]] }; then
        if [[ $top == $user_home || $top == / ]]; then
          print -ru2 -- "$name: not granting $top as a worktree root"
        else
          grants+=("$top")
        fi
      fi
    done
    local granted=" ${aliases[copilot-work]} " dir
    flags=()
    for dir in "${(u)grants[@]}"; do
      [[ $granted == *" --add-dir ${(q)dir} "* ]] || flags+=(--add-dir "$dir")
    done
  }

  # copilot-worktrees [repo ...] [-- copilot-args ...]: copilot-work with
  # access to the worktrees beside each repository main checkout. Unlike
  # copilot-foreman it sets no foreman marker, grants no worker session logs and
  # pre-approves no writes, so edits still ask. Repositories default to the
  # current directory.
  copilot-worktrees() {
    emulate -L zsh
    local -a flags passthrough
    _copilot-worktree-flags copilot-worktrees "$@" || return 2
    eval "${aliases[copilot-work]} ${(j: :)${(q)flags[@]}} ${(j: :)${(q)passthrough[@]}}"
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
    local -a flags passthrough
    local anchor=$HOME/.agent-toolkit
    anchor=${anchor:A}
    _copilot-worktree-flags copilot-foreman "$@" || return 2
    # Worker session logs (events.jsonl), which the foreman reads. Only when
    # present: copilot creates it on first run.
    [[ -d $HOME/.copilot/session-state ]] && flags+=(--add-dir "${HOME:A}/.copilot/session-state")
    flags+=(--allow-tool "write($anchor/data/**)")
    eval "AGENT_TOOLKIT_COPILOT_FOREMAN=1 ${aliases[copilot-work]} ${(j: :)${(q)flags[@]}} ${(j: :)${(q)passthrough[@]}}"
  }
  '
fi
