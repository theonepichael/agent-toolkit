# Personal instructions overlay

Every harness loads one global instructions file, linked from
`claude/CORE_INSTRUCTIONS.md`. The installer provisions that link for the
harnesses you select with `--harness` (Claude Code, Copilot, agy, Pi and
Codex); opencode reads the Claude Code link at `~/.claude/CLAUDE.md`, so select
`claude` too for opencode. To add your own rules on top, write them to
`~/.agent-toolkit/personal-instructions.md` (under
`$AGENT_TOOLKIT_HOME/personal-instructions.md` when `AGENT_TOOLKIT_HOME` is
set) and re-run `./install.sh --harness=<list>` naming the harnesses whose
instruction link you want (a bare `./install.sh` is rejected; add
`--profile=work` on a work-provisioned machine), e.g.
`./install.sh --harness=all` or `./install.sh --harness=claude,pi`. The
installer then writes `~/.agent-toolkit/generated/CORE_INSTRUCTIONS.md` (under
`$AGENT_TOOLKIT_HOME/generated/CORE_INSTRUCTIONS.md` when set) — the core, a
do-not-edit marker, then your file — and retargets each selected harness's
instruction link to it; a harness you do not name keeps its current link.
Selecting every harness you use matters when adding or removing an overlay
(that retargets the links); editing an existing overlay only recomposes the
shared composed file, which every harness already linked to it picks up. It
only reads your file; rollback and uninstall remove the composed copy and
never touch yours. Delete your file and re-run with those harnesses selected
to go back to the bare core.

The composed copy is a snapshot: after a core or overlay edit, re-run the
installer. Until then `--check-links` reports it as `stale-composed`, and the
SessionStart link check prints the same.

On a toolkit-managed machine, run RTK setup with `rtk init --hook-only`.
Put any RTK instruction text you intend to keep in
`~/.agent-toolkit/personal-instructions.md` (or
`$AGENT_TOOLKIT_HOME/personal-instructions.md`) rather than editing the
generated composed instructions file. The installer refuses to overwrite
external drift in that generated file.
