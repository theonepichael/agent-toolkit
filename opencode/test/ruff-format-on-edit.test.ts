import assert from "node:assert/strict"
import {
  chmodSync,
  existsSync,
  mkdirSync,
  mkdtempSync,
  readFileSync,
  rmSync,
  writeFileSync,
} from "node:fs"
import { tmpdir } from "node:os"
import { join, resolve } from "node:path"
import { test } from "node:test"

import { RuffFormatOnEdit } from "../plugin/ruff-format-on-edit"

// opencode v2 hands the edit/write tools {path, content} / {path, oldString,
// newString}, where "path" is relative to the session directory. The plugin
// must resolve it against process.cwd() before deciding whether the target is
// Python, then run ruff from the nearest pyproject root.
const UV_STUB = `#!/bin/sh
printf '%s\\n' "$*" >> "$UV_STUB_LOG"
exit 0
`

type ExecuteAfter = (event: { tool: string; sessionID: string; input: unknown }) => Promise<void>

async function executeAfterHandler(): Promise<ExecuteAfter> {
  let handler: ExecuteAfter | undefined
  const context = {
    tool: {
      hook: async (name: string, callback: ExecuteAfter) => {
        if (name === "execute.after") handler = callback
        return { dispose: async () => {} }
      },
    },
  }
  await RuffFormatOnEdit.setup(context as unknown as Parameters<typeof RuffFormatOnEdit.setup>[0])
  assert.ok(handler, "ruff-format-on-edit must register an execute.after hook")
  return handler
}

test("ruff-format-on-edit formats a .py file written through a relative v2 path", async () => {
  const originalPath = process.env.PATH
  const originalLog = process.env.UV_STUB_LOG
  const originalCwd = process.cwd()
  const root = mkdtempSync(join(tmpdir(), "opencode-ruff-"))
  const bin = join(root, "bin")
  const sessionDir = join(root, "project")
  const uvLog = join(root, "uv.log")
  try {
    mkdirSync(bin, { recursive: true })
    mkdirSync(join(sessionDir, "pkg"), { recursive: true })
    writeFileSync(join(sessionDir, "pyproject.toml"), "[project]\nname = 'x'\n")
    const uv = join(bin, "uv")
    writeFileSync(uv, UV_STUB)
    chmodSync(uv, 0o755)
    process.env.PATH = `${bin}:${originalPath ?? ""}`
    process.env.UV_STUB_LOG = uvLog
    process.chdir(sessionDir)

    const handler = await executeAfterHandler()
    await handler({
      tool: "write",
      sessionID: "ses_test",
      input: { path: "pkg/mod.py", content: "x = 1\n" },
    })

    assert.ok(existsSync(uvLog), "ruff must run for a .py file written via {path}")
    const calls = readFileSync(uvLog, "utf8")
      .trim()
      .split("\n")
      .filter((line) => line.length > 0)
    assert.equal(calls.length, 2)
    const target = resolve(sessionDir, "pkg/mod.py")
    assert.equal(calls[0], `run ruff format ${target}`)
    assert.equal(calls[1], `run ruff check --fix ${target}`)
  } finally {
    process.chdir(originalCwd)
    if (originalPath === undefined) delete process.env.PATH
    else process.env.PATH = originalPath
    if (originalLog === undefined) delete process.env.UV_STUB_LOG
    else process.env.UV_STUB_LOG = originalLog
    rmSync(root, { recursive: true, force: true })
  }
})

test("ruff-format-on-edit leaves non-Python paths alone", async () => {
  const originalPath = process.env.PATH
  const originalLog = process.env.UV_STUB_LOG
  const originalCwd = process.cwd()
  const root = mkdtempSync(join(tmpdir(), "opencode-ruff-"))
  const bin = join(root, "bin")
  const uvLog = join(root, "uv.log")
  try {
    mkdirSync(bin, { recursive: true })
    const uv = join(bin, "uv")
    writeFileSync(uv, UV_STUB)
    chmodSync(uv, 0o755)
    process.env.PATH = `${bin}:${originalPath ?? ""}`
    process.env.UV_STUB_LOG = uvLog
    process.chdir(root)

    const handler = await executeAfterHandler()
    await handler({
      tool: "edit",
      sessionID: "ses_test",
      input: { path: "notes.txt", oldString: "a", newString: "b" },
    })
    assert.equal(existsSync(uvLog), false)
  } finally {
    process.chdir(originalCwd)
    if (originalPath === undefined) delete process.env.PATH
    else process.env.PATH = originalPath
    if (originalLog === undefined) delete process.env.UV_STUB_LOG
    else process.env.UV_STUB_LOG = originalLog
    rmSync(root, { recursive: true, force: true })
  }
})
