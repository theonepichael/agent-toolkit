# GitHub Copilot CLI — pre-approves the shared backlog/pending/standup tooling.
# Copilot's --allow-tool wildcard matching only works on single-word command
# stems (git, gh) per `copilot help permissions` — a per-script pattern like
# shell(python3 ~/.agent-toolkit/scripts/work_tracker.py:*) never matches, so this
# pre-approves python3 broadly rather than just our scripts. Tighten this if
# Copilot ships richer prefix matching (their docs say it's coming).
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
  '
fi
