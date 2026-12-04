import assert from "node:assert/strict"
import { mkdirSync, mkdtempSync, readFileSync, rmSync, writeFileSync } from "node:fs"
import { tmpdir } from "node:os"
import { join, resolve } from "node:path"
import { test } from "node:test"

import { GuardRails } from "../plugin/guard-rails"

// opencode's plugin captures promisify(execFile) at module load, so there is
// no injectable exec seam the way pi's extension has ExtensionAPI.exec. The
// test instead points HOME at a throwaway dir holding a stub guard_rails.py:
// the plugin's real execFile call launches the stub, which records its argv
// to a file named by GUARD_STUB_ARGV and answers an allow verdict. This
// exercises the real call path and both call sites without launching the real
// guard or touching the developer's HOME.
const STUB = `import json, os, sys
with open(os.environ["GUARD_STUB_ARGV"], "a") as f:
    f.write(json.dumps(sys.argv[1:]) + "\\n")
print(json.dumps({"decision": "allow"}))
`

// Real opencode v2 tool payloads (measured against 2.4.4): the shell tool is
// named "shell" and carries {command}; write carries {path, content}; edit
// carries {path, oldString, newString}. "path" is relative to the session
// directory, which the in-process plugin sees as process.cwd().
type ExecuteBefore = (event: { tool: string; sessionID: string; input: unknown }) => Promise<void>

async function executeBeforeHandler(): Promise<ExecuteBefore> {
  let handler: ExecuteBefore | undefined
  const context = {
    tool: {
      hook: async (name: string, callback: ExecuteBefore) => {
        if (name === "execute.before") handler = callback
        return { dispose: async () => {} }
      },
    },
  }
  await GuardRails.setup(context as unknown as Parameters<typeof GuardRails.setup>[0])
  assert.ok(handler, "guard-rails must register an execute.before hook")
  return handler
}

function recordArgv(home: string, argvLog: string): void {
  const scriptDir = join(home, ".agent-toolkit", "scripts")
  mkdirSync(scriptDir, { recursive: true })
  writeFileSync(join(scriptDir, "guard_rails.py"), STUB)
  process.env.GUARD_STUB_ARGV = argvLog
}

function readArgvLines(argvLog: string): string[][] {
  return readFileSync(argvLog, "utf8")
    .trim()
    .split("\n")
    .filter((line) => line.length > 0)
    .map((line) => JSON.parse(line) as string[])
}

test("opencode guard-rails passes v2 tool names and resolves a relative write path", async () => {
  const originalHome = process.env.HOME
  const originalCwd = process.cwd()
  const originalArgvLog = process.env.GUARD_STUB_ARGV
  const home = mkdtempSync(join(tmpdir(), "opencode-guard-rails-"))
  const sessionDir = join(home, "session")
  const argvLog = join(home, "argv.jsonl")
  try {
    mkdirSync(sessionDir, { recursive: true })
    recordArgv(home, argvLog)
    process.env.HOME = home
    process.chdir(sessionDir)

    const handler = await executeBeforeHandler()

    // Shell hook: --tool bash --cwd <cwd> --command <command>
    await handler({ tool: "shell", sessionID: "ses_test", input: { command: "ls" } })
    // Write-family hook: --tool write --cwd <resolved dirname> --path <absolute>
    await handler({
      tool: "write",
      sessionID: "ses_test",
      input: { path: "reports/x.py", content: "print(1)\n" },
    })

    const calls = readArgvLines(argvLog)
    assert.equal(calls.length, 2)
    for (const argv of calls) {
      const harnessIdx = argv.indexOf("--harness")
      assert.ok(harnessIdx >= 0, `expected --harness in argv: ${JSON.stringify(argv)}`)
      assert.equal(argv[harnessIdx + 1], "opencode")
    }
    const [bashCall, writeCall] = calls
    assert.equal(bashCall![bashCall!.indexOf("--tool") + 1], "bash")
    assert.equal(bashCall![bashCall!.indexOf("--cwd") + 1], sessionDir)
    assert.equal(bashCall![bashCall!.indexOf("--command") + 1], "ls")
    assert.equal(writeCall![writeCall!.indexOf("--tool") + 1], "write")
    assert.equal(writeCall![writeCall!.indexOf("--path") + 1], resolve(sessionDir, "reports/x.py"))
    assert.equal(writeCall![writeCall!.indexOf("--cwd") + 1], resolve(sessionDir, "reports"))
  } finally {
    process.chdir(originalCwd)
    if (originalHome === undefined) delete process.env.HOME
    else process.env.HOME = originalHome
    if (originalArgvLog === undefined) delete process.env.GUARD_STUB_ARGV
    else process.env.GUARD_STUB_ARGV = originalArgvLog
    rmSync(home, { recursive: true, force: true })
  }
})
