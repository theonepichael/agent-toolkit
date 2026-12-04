import { Plugin } from "@opencode/plugin/tui"
import type { Context } from "@opencode/plugin/tui/context"
import { readTrustState, writeTrustState } from "../../trust-state"

// opencode v2 TUI plugin. The layer's commands are global (reachable from any
// input mode) so the palette entry, the slash command and the leader chord all
// work from the home screen and from inside a session.
function currentSessionID(ctx: Context): string | undefined {
  const route = ctx.ui.router.current()
  return route.type === "session" ? route.sessionID : undefined
}

function toggle(ctx: Context): void {
  const sessionID = currentSessionID(ctx)
  if (!sessionID) {
    ctx.ui.toast.show({
      title: "Permission gate",
      message: "Open a session first",
      variant: "warning",
    })
    return
  }
  const trusted = !readTrustState(sessionID).trusted
  writeTrustState(sessionID, { trusted })
  ctx.ui.toast.show({
    title: "Permission gate",
    message: trusted
      ? "Trust mode enabled: permission prompts are auto-allowed for this session"
      : "Permission prompts are enabled for this session",
    variant: trusted ? "warning" : "info",
  })
}

export const PermissionGate = Plugin.define({
  id: "permission-gate-tui",
  setup(ctx) {
    ctx.keymap.layer(() => ({
      mode: "global",
      commands: [
        {
          id: "permission-gate.toggle",
          title: "Permission gate: toggle",
          group: "Permission gate",
          bind: "<leader>p",
          palette: true,
          slash: { name: "permission-gate" },
          run: () => toggle(ctx),
        },
      ],
      bindings: ["permission-gate.toggle"],
    }))
  },
})

export default PermissionGate
