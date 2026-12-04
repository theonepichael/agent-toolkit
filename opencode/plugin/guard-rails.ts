import { execFile } from "node:child_process"
import { dirname, isAbsolute, resolve } from "node:path"
import { promisify } from "node:util"
import { Plugin } from "@opencode/plugin"
import { readTrustState } from "../trust-state"

const run = promisify(execFile)

// opencode v2 hands write/edit a path relative to the session directory
// (process.cwd() for an in-process plugin); v1 used an absolute filePath.
// Normalize both to an absolute path so guard_rails.py's realpath() resolves
// against the session, not against wherever the shared server was started.
function targetPath(input: unknown): string | undefined {
  const bag = input as { path?: unknown; filePath?: unknown } | undefined
  const raw = typeof bag?.path === "string" ? bag.path : bag?.filePath
  if (typeof raw !== "string" || !raw) return undefined
  return isAbsolute(raw) ? raw : resolve(process.cwd(), raw)
}

// The verdict logic lives in agent-scripts/guard_rails.py so all five
// harnesses share one source of truth; this plugin only adapts opencode's
// shape to it. Note the asymmetry with the other harnesses: execute.before can
// throw or return, with nothing in between, so opencode has no channel for a
// "warn" verdict. R3 (stale worktree base) is therefore not surfaced here --
// see opencode/CLAUDE_CODE_PARITY.md. A warn degrades to a silent allow rather
// than to a thrown Error.
type Verdict = { decision: "allow" | "deny" | "warn"; reason?: string }

export const GuardRails = Plugin.define({
  id: "guard-rails",
  async setup(ctx) {
    await ctx.tool.hook("execute.before", async (event) => {
      if (readTrustState(event.sessionID).trusted) return
      const tool = event.tool

      // opencode v2 renamed the shell tool from "bash" to "shell"; keep
      // "bash" accepted for any pre-v2 host still calling this hook.
      if (tool === "shell" || tool === "bash") {
        // opencode v2's shell payload carries only {command}; the plugin runs
        // in-process, so process.cwd() is the session's cwd.
        const command = (event.input as { command?: unknown } | undefined)?.command
        if (typeof command !== "string" || !command) return

        let bashVerdict: Verdict
        try {
          const { stdout } = await run(
            "python3",
            [
              `${process.env.HOME}/.agent-toolkit/scripts/guard_rails.py`,
              "--harness",
              "opencode",
              "--tool",
              "bash",
              "--cwd",
              process.cwd(),
              "--command",
              command,
            ],
            { timeout: 5000 },
          )
          bashVerdict = JSON.parse(stdout)
        } catch {
          // Fail open: a guard that cannot answer must not block the loop.
          return
        }

        if (bashVerdict.decision === "deny") {
          throw new Error(bashVerdict.reason || "Blocked by guard-rails")
        }
        return
      }

      if (tool !== "edit" && tool !== "write") return
      const filePath = targetPath(event.input)
      if (!filePath) return

      let verdict: Verdict
      try {
        const { stdout } = await run(
          "python3",
          [
            `${process.env.HOME}/.agent-toolkit/scripts/guard_rails.py`,
            "--harness",
            "opencode",
            "--tool",
            tool,
            "--cwd",
            dirname(filePath),
            "--path",
            filePath,
          ],
          { timeout: 5000 },
        )
        verdict = JSON.parse(stdout)
      } catch {
        // Fail open: a guard that cannot answer must not block the loop.
        return
      }

      if (verdict.decision === "deny") {
        throw new Error(verdict.reason || "Blocked by guard-rails")
      }
    })
  },
})

export default GuardRails
