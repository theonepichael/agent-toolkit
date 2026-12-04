import { execFile } from "node:child_process"
import { homedir } from "node:os"
import { join } from "node:path"
import { Plugin } from "@opencode/plugin"

const NOTIFY_SCRIPT = join(homedir(), ".agent-toolkit", "scripts", "notify.py")

export const NotifyPlugin = Plugin.define({
  id: "notify",
  async setup(ctx) {
    await ctx.session.hook("experimental.idle", async () => {
      try {
        execFile(
          "python3",
          [
            NOTIFY_SCRIPT,
            "--harness",
            "OpenCode",
            "--title",
            "OpenCode",
            "--message",
            "Task completed",
            "--type",
            "completed",
          ],
          {
            timeout: 5000,
            windowsHide: true,
          },
          () => {
            // Best-effort -- never block the session on notification failure.
          },
        )
      } catch {
        // Best-effort -- never block the session on notification failure.
      }
    })
  },
})

export default NotifyPlugin
