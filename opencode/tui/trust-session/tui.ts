import { Plugin } from "@opencode/plugin/tui"
import type { Context } from "@opencode/plugin/tui/context"
import { readTrustState, writeTrustState } from "../../trust-state"

// TUI half of trust-session: the server plugin reads the same trust-state
// file, so toggling here changes guard-rails and permission auto-allow for the
// current session. Kept separate from permission-gate so each can be bound and
// described independently.
function currentSessionID(ctx: Context): string | undefined {
  const route = ctx.ui.router.current()
  return route.type === "session" ? route.sessionID : undefined
}

function toggle(ctx: Context): void {
  const sessionID = currentSessionID(ctx)
  if (!sessionID) {
    ctx.ui.toast.show({
      title: "Trust session",
      message: "Open a session first",
      variant: "warning",
    })
    return
  }
  const trusted = !readTrustState(sessionID).trusted
  writeTrustState(sessionID, { trusted })
  ctx.ui.toast.show({
    title: "Trust session",
    message: trusted
      ? "Trust mode enabled: guard-rails and permission prompts are disabled for this session"
      : "Guard-rails and permission prompts are enabled for this session",
    variant: trusted ? "warning" : "info",
  })
}

export const TrustSession = Plugin.define({
  id: "trust-session-tui",
  setup(ctx) {
    ctx.keymap.layer(() => ({
      mode: "global",
      commands: [
        {
          id: "trust-session.toggle",
          title: "Trust session: toggle",
          group: "Trust session",
          bind: "<leader>d",
          palette: true,
          slash: { name: "trust-session" },
          run: () => toggle(ctx),
        },
      ],
      bindings: ["trust-session.toggle"],
    }))
  },
})

export default TrustSession
