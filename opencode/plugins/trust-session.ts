import { Plugin } from "@opencode/plugin"
import { readTrustState } from "../trust-state"

export const TrustSession = Plugin.define({
  id: "trust-session",
  async setup(ctx) {
    await ctx.permission.hook("evaluate", (event) => {
      if (!readTrustState(event.sessionID).trusted) return
      event.effect = "allow"
    })
  },
})

export default TrustSession
