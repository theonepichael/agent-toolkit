import { execFile } from "node:child_process"
import { existsSync } from "node:fs"
import { dirname, isAbsolute, join, resolve } from "node:path"
import { promisify } from "node:util"
import { Plugin } from "@opencode/plugin"

const run = promisify(execFile)

// opencode v2 hands write/edit a path relative to the session directory
// (process.cwd() for an in-process plugin); v1 used an absolute filePath.
function targetPath(input: unknown): string | undefined {
  const bag = input as { path?: unknown; filePath?: unknown } | undefined
  const raw = typeof bag?.path === "string" ? bag.path : bag?.filePath
  if (typeof raw !== "string" || !raw) return undefined
  return isAbsolute(raw) ? raw : resolve(process.cwd(), raw)
}

function findPyprojectRoot(startDir: string): string | null {
  let dir = startDir
  while (true) {
    if (existsSync(join(dir, "pyproject.toml"))) return dir
    const parent = dirname(dir)
    if (parent === dir) return null
    dir = parent
  }
}

export const RuffFormatOnEdit = Plugin.define({
  id: "ruff-format-on-edit",
  async setup(ctx) {
    await ctx.tool.hook("execute.after", async (event) => {
      if (event.tool !== "edit" && event.tool !== "write") return
      const filePath = targetPath(event.input)
      if (!filePath || !filePath.endsWith(".py")) return
      const root = findPyprojectRoot(dirname(filePath))
      if (!root) return
      try {
        await run("uv", ["run", "ruff", "format", filePath], { cwd: root })
        await run("uv", ["run", "ruff", "check", "--fix", filePath], { cwd: root })
      } catch {
        // Best-effort -- never block the agent loop on a lint failure.
      }
    })
  },
})

export default RuffFormatOnEdit
