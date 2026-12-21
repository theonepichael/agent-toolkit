import { existsSync, mkdtempSync, readFileSync, rmSync } from "node:fs";
import { homedir, tmpdir } from "node:os";
import { join } from "node:path";
import { describe, expect, test } from "./helpers/tap";
import guardRailsExtension, {
  getGitCommitTarget,
  getGuardEffectiveCwd,
  isDangerousRm,
  isGuardRailsEnabled,
  isProtectedPath,
  readTarget,
  resetGuardEffectiveCwd,
} from "../extensions/guard-rails";
import type { ExtensionAPI } from "@earendil-works/pi-coding-agent";

describe("isDangerousRm", () => {
  test("flags rm with both recursive and force (combined short flags)", () => {
    expect(isDangerousRm("rm -rf /")).toBe(true);
    expect(isDangerousRm("rm -fr ./build")).toBe(true);
  });

  test("flags separate short flags", () => {
    expect(isDangerousRm("rm -r -f ./build")).toBe(true);
    expect(isDangerousRm("rm -f -r ./build")).toBe(true);
  });

  test("flags long flags", () => {
    expect(isDangerousRm("rm --recursive --force ./build")).toBe(true);
    expect(isDangerousRm("rm --force --recursive ./build")).toBe(true);
  });

  test("single dangerous dimension is not flagged", () => {
    expect(isDangerousRm("rm -r ./build")).toBe(false);
    expect(isDangerousRm("rm -f file.txt")).toBe(false);
    expect(isDangerousRm("rm file.txt")).toBe(false);
  });

  test("unrelated commands are not flagged", () => {
    expect(isDangerousRm("ls -rf")).toBe(false);
  });

  test("conservative substring match: rm -rf anywhere in the command string flags, even quoted", () => {
    // Known limitation, documented: the matcher has no command-position
    // awareness, so a mention inside a git commit message is flagged too —
    // blocking a safe command (false positive) beats letting a dangerous
    // one through.
    expect(isDangerousRm("git commit -m 'rm -rf cleanup'")).toBe(true);
  });

  test("-- separator ends the flag section, leading or mid-command", () => {
    // Everything after -- is a file name, never a flag. "rm -- -rf" deletes a
    // file literally named "-rf" and is not recursive-force.
    expect(isDangerousRm("rm -- -rf")).toBe(false);
    expect(isDangerousRm("rm file1 -- -rf")).toBe(false);
  });

  test("flags before a -- separator still flag", () => {
    expect(isDangerousRm("rm -rf -- ./build")).toBe(true);
  });
});

describe("isProtectedPath", () => {
  test("env files are protected", () => {
    expect(isProtectedPath(".env")).toBe(true);
    expect(isProtectedPath(".env.local")).toBe(true);
    expect(isProtectedPath("config/.env.production")).toBe(true);
  });

  test(".git and node_modules segments are protected", () => {
    expect(isProtectedPath(".git/config")).toBe(true);
    expect(isProtectedPath("repo/.git/HEAD")).toBe(true);
    expect(isProtectedPath("node_modules/pkg/index.js")).toBe(true);
  });

  test("ordinary paths are not protected", () => {
    expect(isProtectedPath("src/index.ts")).toBe(false);
    expect(isProtectedPath("environment")).toBe(false);
    expect(isProtectedPath("")).toBe(false);
  });

  test("windows-style separators are normalized", () => {
    expect(isProtectedPath("repo\\.git\\config")).toBe(true);
    expect(isProtectedPath("C:\\repo\\.env")).toBe(true);
  });
});

describe("getGitCommitTarget", () => {
  test("plain commit uses the default cwd", () => {
    expect(getGitCommitTarget("git commit -m 'x'", "/repo")).toEqual({
      isCommit: true,
      cwd: "/repo",
    });
  });

  test("absolute -C overrides the default cwd", () => {
    expect(getGitCommitTarget("git -C /other commit -m 'x'", "/repo")).toEqual({
      isCommit: true,
      cwd: "/other",
    });
  });

  test("relative -C resolves against the default cwd", () => {
    expect(getGitCommitTarget("git -C sub commit", "/repo")).toEqual({
      isCommit: true,
      cwd: "/repo/sub",
    });
  });

  test("glued -C<dir> form resolves the same way", () => {
    expect(getGitCommitTarget("git -Csub commit", "/repo")).toEqual({
      isCommit: true,
      cwd: "/repo/sub",
    });
  });

  test("non-commit git commands are not a commit target", () => {
    expect(getGitCommitTarget("git status", "/repo")).toEqual({ isCommit: false, cwd: "/repo" });
    expect(getGitCommitTarget("git -C /other log", "/repo")).toEqual({
      isCommit: false,
      cwd: "/repo",
    });
  });

  test("finds the commit subcommand in a compound command", () => {
    expect(getGitCommitTarget("ls; git commit -m 'x'", "/repo")).toEqual({
      isCommit: true,
      cwd: "/repo",
    });
  });

  test("non-git commands are not a commit target", () => {
    expect(getGitCommitTarget("echo hello", "/repo")).toEqual({ isCommit: false, cwd: "/repo" });
  });

  test("a leading cd sets the commit cwd", () => {
    expect(getGitCommitTarget("cd /worktree && git commit -m 'x'", "/repo")).toEqual({
      isCommit: true,
      cwd: "/worktree",
    });
  });

  test("a relative cd resolves against the default cwd", () => {
    expect(getGitCommitTarget("cd sub && git commit", "/repo")).toEqual({
      isCommit: true,
      cwd: "/repo/sub",
    });
  });

  test("cd works with ; and newline separators too", () => {
    expect(getGitCommitTarget("cd /worktree ; git commit", "/repo")).toEqual({
      isCommit: true,
      cwd: "/worktree",
    });
    expect(getGitCommitTarget("cd /worktree\ngit commit", "/repo")).toEqual({
      isCommit: true,
      cwd: "/worktree",
    });
  });

  test("a quoted cd target is unquoted", () => {
    expect(getGitCommitTarget('cd "/my worktree" && git commit', "/repo")).toEqual({
      isCommit: true,
      cwd: "/my worktree",
    });
  });

  test("an explicit -C beats a preceding cd", () => {
    expect(getGitCommitTarget("cd /worktree && git -C /other commit", "/repo")).toEqual({
      isCommit: true,
      cwd: "/other",
    });
  });

  test("a relative -C resolves against the cd'd directory", () => {
    expect(getGitCommitTarget("cd /worktree && git -C sub commit", "/repo")).toEqual({
      isCommit: true,
      cwd: "/worktree/sub",
    });
  });

  test("chained cds accumulate", () => {
    expect(getGitCommitTarget("cd /worktree && cd sub && git commit", "/repo")).toEqual({
      isCommit: true,
      cwd: "/worktree/sub",
    });
  });

  test("a cd with no resolvable target leaves the cwd alone", () => {
    expect(getGitCommitTarget("cd && git commit", "/repo")).toEqual({
      isCommit: true,
      cwd: "/repo",
    });
    expect(getGitCommitTarget("cd - && git commit", "/repo")).toEqual({
      isCommit: true,
      cwd: "/repo",
    });
  });

  test("a cd after the commit does not affect it", () => {
    expect(getGitCommitTarget("git commit && cd /worktree", "/repo")).toEqual({
      isCommit: true,
      cwd: "/repo",
    });
  });
});

describe("guard-rails cwd-change integration", () => {
  test("updates effective cwd when cwd-change event is emitted", () => {
    resetGuardEffectiveCwd();
    expect(getGuardEffectiveCwd()).toBeNull();

    const eventListeners = new Map<string, ((data: any) => void)[]>();
    const mockPi = {
      events: {
        on: (name: string, handler: (data: any) => void) => {
          const list = eventListeners.get(name) ?? [];
          list.push(handler);
          eventListeners.set(name, list);
        },
      },
      on: () => {},
      registerCommand: () => {},
    } as unknown as ExtensionAPI;

    guardRailsExtension(mockPi);

    const cwdChangeHandlers = eventListeners.get("cwd-change");
    expect(cwdChangeHandlers).toBeDefined();
    expect(cwdChangeHandlers?.length).toBe(1);

    cwdChangeHandlers![0]({ cwd: "/new/worktree/dir" });
    expect(getGuardEffectiveCwd()).toBe("/new/worktree/dir");

    // Invalid payloads are safely ignored
    cwdChangeHandlers![0]({ cwd: "" });
    expect(getGuardEffectiveCwd()).toBe("/new/worktree/dir");

    cwdChangeHandlers![0]({ cwd: 123 });
    expect(getGuardEffectiveCwd()).toBe("/new/worktree/dir");

    resetGuardEffectiveCwd();
    expect(getGuardEffectiveCwd()).toBeNull();
  });
});

describe("/guard-rails command", () => {
  function loadCommand() {
    const commands: Record<string, { handler: (args: string, ctx: any) => Promise<void> }> = {};
    const mockPi = {
      events: { on: () => () => {}, emit: () => {} },
      on: () => {},
      registerCommand: (name: string, opts: any) => {
        commands[name] = opts;
      },
    } as unknown as ExtensionAPI;
    guardRailsExtension(mockPi);
    return commands["guard-rails"]!;
  }

  function makeCtx() {
    const notices: { message: string; level: string }[] = [];
    return {
      ctx: { ui: { notify: (message: string, level: string) => notices.push({ message, level }) } },
      notices,
    };
  }

  test("off argument disables guard rails", async () => {
    const cmd = loadCommand();
    const { ctx, notices } = makeCtx();
    await cmd.handler("off", ctx);
    expect(isGuardRailsEnabled()).toBe(false);
    expect(notices[0]?.level).toBe("warning");
  });

  test("on argument enables guard rails", async () => {
    const cmd = loadCommand();
    const { ctx, notices } = makeCtx();
    await cmd.handler("off", ctx);
    await cmd.handler("on", ctx);
    expect(isGuardRailsEnabled()).toBe(true);
    expect(notices[1]?.level).toBe("info");
  });

  test("bare invocation toggles state", async () => {
    const cmd = loadCommand();
    const { ctx } = makeCtx();
    await cmd.handler("on", ctx);
    expect(isGuardRailsEnabled()).toBe(true);

    await cmd.handler("", ctx);
    expect(isGuardRailsEnabled()).toBe(false);

    await cmd.handler("", ctx);
    expect(isGuardRailsEnabled()).toBe(true);
  });

  test("status reports state without modifying it", async () => {
    const cmd = loadCommand();
    const { ctx, notices } = makeCtx();
    await cmd.handler("on", ctx);
    await cmd.handler("status", ctx);
    expect(isGuardRailsEnabled()).toBe(true);
    expect(notices.some((n) => n.message.includes("Guard rails is enabled"))).toBe(true);
  });
});

describe("write handler delegates to the shared guard", () => {
  function loadWriteHandler() {
    const listeners = new Map<string, ((...args: any[]) => any)[]>();
    const execCalls: { cmd: string; argv: string[] }[] = [];
    let execResponse = { code: 0, stdout: JSON.stringify({ decision: "allow" }), stderr: "" };
    const mockPi = {
      events: {
        on: (event: string, handler: (...args: any[]) => any) => {
          const list = listeners.get(event) ?? [];
          list.push(handler);
          listeners.set(event, list);
          return () => {};
        },
        emit: () => {},
      },
      on: (event: string, handler: (...args: any[]) => any) => {
        const list = listeners.get(event) ?? [];
        list.push(handler);
        listeners.set(event, list);
      },
      registerCommand: () => {},
      exec: async (cmd: string, argv: string[]) => {
        execCalls.push({ cmd, argv });
        return execResponse;
      },
    } as unknown as ExtensionAPI;
    guardRailsExtension(mockPi);
    const handler = listeners.get("tool_call")?.[0];
    if (!handler) throw new Error("write handler not registered");
    return {
      handler,
      execCalls,
      changeCwd: (cwd: string) => listeners.get("cwd-change")?.[0]?.({ cwd }),
      setResponse: (r: { code: number; stdout: string; stderr: string }) => {
        execResponse = r;
      },
    };
  }

  test("resolves a relative write target against the session cwd", async () => {
    const { handler, execCalls, setResponse } = loadWriteHandler();
    setResponse({
      code: 0,
      stdout: JSON.stringify({ decision: "deny", reason: "main-checkout-write" }),
      stderr: "",
    });
    const event = { toolName: "write", input: { path: "reports/x.py" } };
    const result = await handler(event, { hasUI: false, cwd: "/repo" });
    expect(result).toEqual({ block: true, reason: "main-checkout-write" });
    expect(execCalls.length).toBe(1);
    const argv = execCalls[0]!.argv;
    expect(argv[argv.indexOf("--path") + 1]).toBe("/repo/reports/x.py");
    expect(argv[argv.indexOf("--cwd") + 1]).toBe("/repo/reports");
  });

  test("normalizes unicode spaces in a relative write path", async () => {
    const { handler, execCalls } = loadWriteHandler();
    await handler(
      { toolName: "write", input: { path: "release\u00a0notes/summary.txt" } },
      { hasUI: false, cwd: "/projects" },
    );
    expect(execCalls[0]!.argv[execCalls[0]!.argv.indexOf("--path") + 1]).toBe(
      "/projects/release notes/summary.txt",
    );
  });

  test("resolves a relative edit target against the changed cwd", async () => {
    resetGuardEffectiveCwd();
    try {
      const { handler, execCalls, changeCwd } = loadWriteHandler();
      changeCwd("/repo/sub");
      const event = { toolName: "edit", input: { path: "reports/x.py" } };
      await handler(event, { hasUI: false, cwd: "/repo" });
      expect(execCalls.length).toBe(1);
      const argv = execCalls[0]!.argv;
      expect(argv[argv.indexOf("--path") + 1]).toBe("/repo/sub/reports/x.py");
      expect(argv[argv.indexOf("--cwd") + 1]).toBe("/repo/sub/reports");
      execCalls.length = 0;
      await handler(
        { toolName: "write", input: { path: "~/notes.md" } },
        { hasUI: false, cwd: "/repo" },
      );
      expect(execCalls[0]!.argv[execCalls[0]!.argv.indexOf("--path") + 1]).toBe(
        "/repo/sub/~/notes.md",
      );
    } finally {
      resetGuardEffectiveCwd();
    }
  });

  test("expands a tilde before any real cwd change", async () => {
    resetGuardEffectiveCwd();
    try {
      const { handler, execCalls, changeCwd } = loadWriteHandler();
      changeCwd("/repo");
      await handler(
        { toolName: "write", input: { path: "~/notes.md" } },
        { hasUI: false, cwd: "/repo" },
      );
      expect(execCalls[0]!.argv[execCalls[0]!.argv.indexOf("--path") + 1]).toBe(
        join(homedir(), "notes.md"),
      );
    } finally {
      resetGuardEffectiveCwd();
    }
  });

  test("preserves an absolute target's exact spelling and an empty path", async () => {
    const { handler, execCalls } = loadWriteHandler();
    for (const [path, expected] of [
      ["/repo/docs/notes.md ", "/repo/docs/notes.md "],
      ["/repo/docs/../notes.md", "/repo/docs/../notes.md"],
      ["", ""],
      ["@/tmp/notes.md", "@/tmp/notes.md"],
      ["file:///tmp/notes.md", "file:///tmp/notes.md"],
    ] as const) {
      execCalls.length = 0;
      await handler({ toolName: "write", input: { path } }, { hasUI: false, cwd: "/repo" });
      expect(execCalls[0]!.argv[execCalls[0]!.argv.indexOf("--path") + 1]).toBe(expected);
    }
  });

  test("blocks a write when the shared guard denies", async () => {
    const { handler, execCalls, setResponse } = loadWriteHandler();
    setResponse({
      code: 0,
      stdout: JSON.stringify({ decision: "deny", reason: "main-checkout-write" }),
      stderr: "",
    });
    const event = { toolName: "write", input: { path: "/repo/reports/local/x.py" } };
    const result = await handler(event, { hasUI: false, cwd: "/repo" });
    expect(result).toEqual({ block: true, reason: "main-checkout-write" });
    expect(execCalls.length).toBe(1);
    expect(execCalls[0]!.cmd).toBe("python3");
    expect(execCalls[0]!.argv).toContain("--tool");
    expect(execCalls[0]!.argv).toContain("write");
    expect(execCalls[0]!.argv).toContain("/repo/reports/local/x.py");
  });

  test("passes --harness pi so the shared guard labels pi's audit rows", async () => {
    const { handler, execCalls } = loadWriteHandler();
    const event = { toolName: "write", input: { path: "/repo/reports/local/x.py" } };
    await handler(event, { hasUI: false, cwd: "/repo" });
    expect(execCalls.length).toBe(1);
    const argv = execCalls[0]!.argv;
    const harnessIdx = argv.indexOf("--harness");
    expect(harnessIdx).toBeGreaterThanOrEqual(0);
    expect(argv[harnessIdx + 1]).toBe("pi");
  });

  test("does not block a write when the shared guard allows", async () => {
    const { handler, execCalls } = loadWriteHandler();
    const event = { toolName: "write", input: { path: "/repo/reports/local/x.py" } };
    const result = await handler(event, { hasUI: false, cwd: "/repo" });
    expect(result).toBeUndefined();
    expect(execCalls.length).toBe(1);
  });

  test("protected paths are blocked without consulting the shared guard", async () => {
    const { handler, execCalls } = loadWriteHandler();
    const event = { toolName: "write", input: { path: "/repo/.env" } };
    const result = await handler(event, { hasUI: false, cwd: "/repo" });
    expect(result).toEqual({
      block: true,
      reason: 'Path "/repo/.env" is protected by guard-rails',
    });
    expect(execCalls.length).toBe(0);
  });

  test("blocks question-answers writes and honors GUARD_RAILS_OFF", async () => {
    const toolkitHome = "/tmp/atk-qa-guard-home";
    const savedToolkit = process.env.AGENT_TOOLKIT_HOME;
    const savedOff = process.env.GUARD_RAILS_OFF;
    process.env.AGENT_TOOLKIT_HOME = toolkitHome;
    try {
      const { handler, execCalls } = loadWriteHandler();
      const ctx = { hasUI: false, cwd: "/repo" };
      const target = join(toolkitHome, "data", "question-answers", "s", "call.json");
      for (const path of [target, `@${target}`]) {
        const result = await handler({ toolName: "write", input: { path } }, ctx);
        expect(result?.block).toBe(true);
      }
      expect(execCalls.length).toBe(0);
      process.env.GUARD_RAILS_OFF = "1";
      const allowed = await handler({ toolName: "write", input: { path: target } }, ctx);
      expect(allowed).toBeUndefined();
      expect(execCalls.length).toBe(1);
    } finally {
      if (savedToolkit === undefined) delete process.env.AGENT_TOOLKIT_HOME;
      else process.env.AGENT_TOOLKIT_HOME = savedToolkit;
      if (savedOff === undefined) delete process.env.GUARD_RAILS_OFF;
      else process.env.GUARD_RAILS_OFF = savedOff;
    }
  });
});

describe("bash handler delegates to the shared guard", () => {
  function loadBashHandler() {
    const listeners = new Map<string, ((...args: any[]) => any)[]>();
    const execCalls: { cmd: string; argv: string[] }[] = [];
    let execResponse = { code: 0, stdout: JSON.stringify({ decision: "allow" }), stderr: "" };
    const mockPi = {
      events: { on: () => () => {}, emit: () => {} },
      on: (event: string, handler: (...args: any[]) => any) => {
        const list = listeners.get(event) ?? [];
        list.push(handler);
        listeners.set(event, list);
      },
      registerCommand: () => {},
      exec: async (cmd: string, argv: string[]) => {
        execCalls.push({ cmd, argv });
        return execResponse;
      },
    } as unknown as ExtensionAPI;
    guardRailsExtension(mockPi);
    const handler = listeners.get("tool_call")?.[0];
    if (!handler) throw new Error("bash handler not registered");
    return {
      handler,
      execCalls,
      setResponse: (r: { code: number; stdout: string; stderr: string }) => {
        execResponse = r;
      },
    };
  }

  test("passes --harness pi so the shared guard labels pi's audit rows", async () => {
    const { handler, execCalls } = loadBashHandler();
    const event = { toolName: "bash", input: { command: "ls" } };
    const result = await handler(event, { hasUI: false, cwd: "/repo" });
    expect(result).toBeUndefined();
    expect(execCalls.length).toBe(1);
    const argv = execCalls[0]!.argv;
    const harnessIdx = argv.indexOf("--harness");
    expect(harnessIdx).toBeGreaterThanOrEqual(0);
    expect(argv[harnessIdx + 1]).toBe("pi");
    expect(argv).toContain("--tool");
    expect(argv).toContain("bash");
    expect(argv).toContain("ls");
  });

  test("a worker session fails closed when the shared guard cannot answer", async () => {
    const saved = process.env.AGENT_TOOLKIT_WORKER;
    const savedToolkit = process.env.AGENT_TOOLKIT_HOME;
    const auditRoot = mkdtempSync(join(tmpdir(), "atk-pi-noverdict-"));
    process.env.AGENT_TOOLKIT_HOME = auditRoot;
    const noAnswers = [
      { code: 1, stdout: "", stderr: "Traceback" },
      { code: 0, stdout: "{}", stderr: "" },
    ];
    try {
      for (const [worker, response] of [undefined, "atk-toy-item"].flatMap((w) =>
        noAnswers.map((r) => [w, r] as const),
      )) {
        if (worker === undefined) delete process.env.AGENT_TOOLKIT_WORKER;
        else process.env.AGENT_TOOLKIT_WORKER = worker;
        const { handler, setResponse } = loadBashHandler();
        setResponse(response);
        const bash = await handler(
          { toolName: "bash", input: { command: "git commit -m x" } },
          { hasUI: false, cwd: "/repo" },
        );
        const write = await handler(
          { toolName: "write", input: { path: "/repo/x.py" } },
          { hasUI: false, cwd: "/repo" },
        );
        if (worker === undefined) {
          expect(bash).toBeUndefined();
          expect(write).toBeUndefined();
        } else {
          expect(bash?.block).toBe(true);
          expect(write?.block).toBe(true);
        }
      }
    } finally {
      if (saved === undefined) delete process.env.AGENT_TOOLKIT_WORKER;
      else process.env.AGENT_TOOLKIT_WORKER = saved;
      if (savedToolkit === undefined) delete process.env.AGENT_TOOLKIT_HOME;
      else process.env.AGENT_TOOLKIT_HOME = savedToolkit;
      rmSync(auditRoot, { recursive: true, force: true });
    }
  });

  test("a worker session fails closed when the shared guard call throws", async () => {
    const saved = process.env.AGENT_TOOLKIT_WORKER;
    const savedToolkit = process.env.AGENT_TOOLKIT_HOME;
    const auditRoot = mkdtempSync(join(tmpdir(), "atk-pi-noverdict-"));
    process.env.AGENT_TOOLKIT_HOME = auditRoot;
    process.env.AGENT_TOOLKIT_WORKER = "atk-toy-item";
    try {
      const listeners = new Map<string, ((...args: any[]) => any)[]>();
      const mockPi = {
        events: { on: () => () => {}, emit: () => {} },
        on: (event: string, handler: (...args: any[]) => any) => {
          listeners.set(event, [...(listeners.get(event) ?? []), handler]);
        },
        registerCommand: () => {},
        exec: async () => {
          throw new Error("timed out");
        },
      } as unknown as ExtensionAPI;
      guardRailsExtension(mockPi);
      const handler = listeners.get("tool_call")![0]!;
      const result = await handler(
        { toolName: "bash", input: { command: "ls" } },
        { hasUI: false, cwd: "/repo" },
      );
      expect(result?.block).toBe(true);
    } finally {
      if (saved === undefined) delete process.env.AGENT_TOOLKIT_WORKER;
      else process.env.AGENT_TOOLKIT_WORKER = saved;
      if (savedToolkit === undefined) delete process.env.AGENT_TOOLKIT_HOME;
      else process.env.AGENT_TOOLKIT_HOME = savedToolkit;
      rmSync(auditRoot, { recursive: true, force: true });
    }
  });

  function withAuditRoot(fn: (log: string) => Promise<void>): Promise<void> {
    const root = mkdtempSync(join(tmpdir(), "atk-pi-guard-audit-"));
    const saved = {
      HOME: process.env.HOME,
      AGENT_TOOLKIT_HOME: process.env.AGENT_TOOLKIT_HOME,
      AGENT_TOOLKIT_WORKER: process.env.AGENT_TOOLKIT_WORKER,
    };
    process.env.HOME = root;
    process.env.AGENT_TOOLKIT_HOME = root;
    return fn(join(root, "data", "guard_rails_audit.jsonl")).finally(() => {
      for (const [key, value] of Object.entries(saved)) {
        if (value === undefined) delete process.env[key];
        else process.env[key] = value;
      }
      rmSync(root, { recursive: true, force: true });
    });
  }

  const invoke = (handler: any) =>
    handler({ toolName: "bash", input: { command: "ls" } }, { hasUI: false, cwd: "/repo" });

  test("a worker's no-verdict deny appends a guard-error audit row", async () => {
    await withAuditRoot(async (log) => {
      process.env.AGENT_TOOLKIT_WORKER = "atk-w1";
      const { handler, setResponse } = loadBashHandler();
      setResponse({ code: 0, stdout: "{}", stderr: "" });
      expect((await invoke(handler))?.block).toBe(true);
      expect(existsSync(log)).toBe(true);
      const row = JSON.parse(readFileSync(log, "utf8").trim());
      expect([row.rule, row.worker, row.harness, row.decision, row.target]).toEqual([
        "worker-guard-error",
        "atk-w1",
        "pi",
        "deny",
        "",
      ]);
      expect(row.nonce).toMatch(/^[0-9a-f]{32}$/);
    });
  });

  test("no audit row for interactive sessions or a usable stdout verdict", async () => {
    await withAuditRoot(async (log) => {
      // Positive control: one real worker deny writes exactly one row.
      process.env.AGENT_TOOLKIT_WORKER = "atk-w1";
      const baseline = loadBashHandler();
      baseline.setResponse({ code: 0, stdout: "{}", stderr: "" });
      await invoke(baseline.handler);
      const lineCount = () =>
        existsSync(log) ? readFileSync(log, "utf8").trim().split("\n").length : 0;
      expect(lineCount()).toBe(1);
      delete process.env.AGENT_TOOLKIT_WORKER;
      const interactive = loadBashHandler();
      interactive.setResponse({ code: 0, stdout: "{}", stderr: "" });
      await invoke(interactive.handler);
      expect(lineCount()).toBe(1);
      process.env.AGENT_TOOLKIT_WORKER = "atk-w1";
      const usable = loadBashHandler();
      usable.setResponse({ code: 1, stdout: JSON.stringify({ decision: "deny" }), stderr: "" });
      await invoke(usable.handler);
      expect(lineCount()).toBe(1);
    });
  });
});

describe("readTarget", () => {
  test("resolves a relative path against the given cwd", () => {
    expect(readTarget("src/x.py", "/repo")).toBe("/repo/src/x.py");
  });

  test("a missing path uses the cwd (pi grep's omitted path)", () => {
    expect(readTarget(undefined, "/repo/sub")).toBe("/repo/sub");
    expect(readTarget("  ", "/repo/sub")).toBe("/repo/sub");
  });

  test("expands a leading tilde (pi leaves it literal)", () => {
    expect(readTarget("~/.agent-toolkit/data", "/repo")).toBe(
      join(homedir(), ".agent-toolkit", "data"),
    );
  });
});

describe("read handler routes worker reads to the shared guard", () => {
  function withWorker<T>(fn: () => Promise<T>): Promise<T> {
    const saved = process.env.AGENT_TOOLKIT_WORKER;
    process.env.AGENT_TOOLKIT_WORKER = "atk-toy-item";
    return fn().finally(() => {
      if (saved === undefined) delete process.env.AGENT_TOOLKIT_WORKER;
      else process.env.AGENT_TOOLKIT_WORKER = saved;
    });
  }

  function loadReadHandler() {
    const listeners = new Map<string, ((...args: any[]) => any)[]>();
    const execCalls: { cmd: string; argv: string[] }[] = [];
    let execResponse = { code: 0, stdout: JSON.stringify({ decision: "allow" }), stderr: "" };
    const mockPi = {
      events: {
        on: (event: string, handler: (...args: any[]) => any) => {
          const list = listeners.get(event) ?? [];
          list.push(handler);
          listeners.set(event, list);
          return () => {};
        },
        emit: () => {},
      },
      on: (event: string, handler: (...args: any[]) => any) => {
        const list = listeners.get(event) ?? [];
        list.push(handler);
        listeners.set(event, list);
      },
      registerCommand: () => {},
      exec: async (cmd: string, argv: string[]) => {
        execCalls.push({ cmd, argv });
        return execResponse;
      },
    } as unknown as ExtensionAPI;
    guardRailsExtension(mockPi);
    const handler = listeners.get("tool_call")?.[0];
    if (!handler) throw new Error("read handler not registered");
    return {
      handler,
      execCalls,
      changeCwd: (cwd: string) => listeners.get("cwd-change")?.[0]?.({ cwd }),
      setResponse: (r: { code: number; stdout: string; stderr: string }) => {
        execResponse = r;
      },
    };
  }

  test("a marked worker's read is blocked when the shared guard denies", () =>
    withWorker(async () => {
      const { handler, execCalls, setResponse } = loadReadHandler();
      setResponse({
        code: 0,
        stdout: JSON.stringify({ decision: "deny", reason: "the verifier token directory" }),
        stderr: "",
      });
      const result = await handler(
        { toolName: "read", input: { path: "/tmp/verifier/atk-toy-item.token" } },
        { hasUI: false, cwd: "/repo" },
      );
      expect(result).toEqual({ block: true, reason: "the verifier token directory" });
      expect(execCalls.length).toBe(1);
      const argv = execCalls[0]!.argv;
      expect(argv).toContain("read");
      expect(argv).toContain("/tmp/verifier/atk-toy-item.token");
      expect(argv.filter((a) => a === "--harness").length).toBe(1);
      expect(argv[argv.indexOf("--harness") + 1]).toBe("pi");
    }));

  test("an unmarked read does not call the guard at all", async () => {
    const saved = process.env.AGENT_TOOLKIT_WORKER;
    delete process.env.AGENT_TOOLKIT_WORKER;
    try {
      const { handler, execCalls } = loadReadHandler();
      const result = await handler(
        { toolName: "read", input: { path: "/repo/README.md" } },
        { hasUI: false, cwd: "/repo" },
      );
      expect(result).toBeUndefined();
      expect(execCalls.length).toBe(0);
    } finally {
      if (saved !== undefined) process.env.AGENT_TOOLKIT_WORKER = saved;
    }
  });

  test("grep with no path checks the effective cwd after a cwd change", () =>
    withWorker(async () => {
      resetGuardEffectiveCwd();
      const { handler, execCalls, changeCwd } = loadReadHandler();
      changeCwd("/repo/sub");
      await handler({ toolName: "grep", input: { pattern: "x" } }, { hasUI: false, cwd: "/repo" });
      const argv = execCalls[0]!.argv;
      expect(argv[argv.indexOf("--path") + 1]).toBe("/repo/sub");
      expect(argv[argv.indexOf("--cwd") + 1]).toBe("/repo/sub");
      resetGuardEffectiveCwd();
    }));

  test("a leading tilde is expanded before the guard is called", () =>
    withWorker(async () => {
      const { handler, execCalls } = loadReadHandler();
      await handler(
        { toolName: "read", input: { path: "~/.agent-toolkit/data/backlog" } },
        { hasUI: false, cwd: "/repo" },
      );
      const argv = execCalls[0]!.argv;
      expect(argv[argv.indexOf("--path") + 1]).toBe(
        join(homedir(), ".agent-toolkit", "data", "backlog"),
      );
    }));

  test("a read with no path sends an empty target, not the cwd", () =>
    withWorker(async () => {
      const { handler, execCalls } = loadReadHandler();
      await handler({ toolName: "read", input: {} }, { hasUI: false, cwd: "/repo" });
      const argv = execCalls[0]!.argv;
      expect(argv[argv.indexOf("--path") + 1]).toBe("");
    }));

  test("a non-string grep path is malformed, not an omitted path", () =>
    withWorker(async () => {
      const { handler, execCalls } = loadReadHandler();
      await handler(
        { toolName: "grep", input: { path: 7, pattern: "x" } },
        { hasUI: false, cwd: "/repo" },
      );
      const argv = execCalls[0]!.argv;
      expect(argv[argv.indexOf("--path") + 1]).toBe("");
    }));
});
