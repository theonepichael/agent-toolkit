import { describe, expect, test } from "./helpers/tap";
import workTrackerExtension, {
  assertFields,
  assertNotNumericIdentity,
  buildArgv,
  type Action,
  type WorkTrackerParams,
} from "../extensions/work-tracker-tool";

describe("assertNotNumericIdentity", () => {
  test("rejects numeric slugs on mutating actions", () => {
    for (const action of [
      "update",
      "start",
      "block",
      "integration_merge",
      "pending_update",
      "sendback",
    ] as Action[]) {
      expect(() => assertNotNumericIdentity(action, { action, slug: "17" })).toThrow(
        /slug must be a slug|secondarySlug must be a slug/,
      );
    }
  });

  test("rejects numeric secondarySlug too", () => {
    expect(() =>
      assertNotNumericIdentity("block", { action: "block", slug: "abc", secondarySlug: "9" }),
    ).toThrow(/secondarySlug must be a slug/);
  });

  test("slugs pass through", () => {
    expect(() =>
      assertNotNumericIdentity("update", { action: "update", slug: "example-item" }),
    ).not.toThrow();
  });

  test("non-mutating actions accept numeric positions (read-only resolution)", () => {
    expect(() => assertNotNumericIdentity("show", { action: "show", slug: "17" })).not.toThrow();
  });
});

describe("assertFields", () => {
  test("valid field sets pass", () => {
    expect(() =>
      assertFields("update", { action: "update", slug: "abc", patch: {} }),
    ).not.toThrow();
    expect(() => assertFields("render", { action: "render" })).not.toThrow();
  });

  test("missing required fields are reported", () => {
    expect(() => assertFields("update", { action: "update", slug: "abc" })).toThrow(
      "requires: patch",
    );
    expect(() => assertFields("update", { action: "update", patch: {} })).toThrow(/requires: slug/);
  });

  test("fields outside the action's allowlist are rejected", () => {
    expect(() => assertFields("show", { action: "show", slug: "abc", raw: true })).toThrow(
      "does not accept: raw",
    );
  });

  test("add/pending_add require patch.id", () => {
    expect(() => assertFields("add", { action: "add", patch: {} })).toThrow("requires patch.id");
    expect(() =>
      assertFields("pending_add", { action: "pending_add", patch: { id: "x" } }),
    ).not.toThrow();
  });

  test("prune requires force: true", () => {
    expect(() => assertFields("prune", { action: "prune", force: false })).toThrow(
      /requires force: true/,
    );
    expect(() => assertFields("prune", { action: "prune", force: true })).not.toThrow();
  });

  test("start accepts optional force/allowMain/claimedBy/cwd", () => {
    expect(() =>
      assertFields("start", {
        action: "start",
        slug: "abc",
        force: true,
        allowMain: true,
        claimedBy: "pi",
        cwd: "/worktree",
      }),
    ).not.toThrow();
    expect(() => assertFields("start", { action: "start", slug: "abc" })).not.toThrow();
  });

  test("reopen accepts optional force but not the start-only flags", () => {
    expect(() => assertFields("reopen", { action: "reopen", slug: "abc" })).not.toThrow();
    expect(() =>
      assertFields("reopen", { action: "reopen", slug: "abc", force: true }),
    ).not.toThrow();
    expect(() =>
      assertFields("reopen", { action: "reopen", slug: "abc", allowMain: true }),
    ).toThrow("does not accept: allowMain");
    expect(() => assertFields("reopen", { action: "reopen" })).toThrow(/requires: slug/);
  });

  test("obe requires slug and exactly one of reason, reasonFile", () => {
    expect(() => assertFields("obe", { action: "obe", slug: "abc", reason: "moot" })).not.toThrow();
    expect(() =>
      assertFields("obe", {
        action: "obe",
        slug: "abc",
        reasonFile: "/tmp/r",
        supersededBy: "other-item",
        force: true,
      }),
    ).not.toThrow();
    expect(() => assertFields("obe", { action: "obe", slug: "abc" })).toThrow(
      "exactly one of reason, reasonFile",
    );
    expect(() =>
      assertFields("obe", { action: "obe", slug: "abc", reason: "x", reasonFile: "/tmp/r" }),
    ).toThrow("exactly one of reason, reasonFile");
    expect(() => assertFields("obe", { action: "obe", reason: "x" })).toThrow(/requires: slug/);
  });

  test("obe rejects a numeric slug", () => {
    expect(() =>
      assertNotNumericIdentity("obe", { action: "obe", slug: "3", reason: "x" }),
    ).toThrow(/must be a slug/);
  });

  test("worktree requires slug or repo and accepts optional flags", () => {
    expect(() => assertFields("worktree", { action: "worktree" })).toThrow(
      'action "worktree" requires slug or repo',
    );
    expect(() => assertFields("worktree", { action: "worktree", slug: "atk-1" })).not.toThrow();
    expect(() =>
      assertFields("worktree", { action: "worktree", repo: "/path/to/repo" }),
    ).not.toThrow();
    expect(() =>
      assertFields("worktree", {
        action: "worktree",
        slug: "atk-1",
        force: true,
        skipBootstrap: true,
        branch: "feat",
      }),
    ).not.toThrow();
  });

  test("integration_merge requires slug and accepts repo, branch, push", () => {
    expect(() => assertFields("integration_merge", { action: "integration_merge" })).toThrow(
      "requires: slug",
    );
    expect(() =>
      assertFields("integration_merge", { action: "integration_merge", slug: "abc" }),
    ).not.toThrow();
    expect(() =>
      assertFields("integration_merge", {
        action: "integration_merge",
        slug: "abc",
        repo: "/path/to/repo",
        branch: "custom-branch",
        push: true,
      }),
    ).not.toThrow();
    expect(() =>
      assertFields("integration_merge", {
        action: "integration_merge",
        slug: "abc",
        force: true,
      }),
    ).toThrow("does not accept: force");
  });

  test("acceptance_set requires slug, acceptance, and if_rev", () => {
    expect(() => assertFields("acceptance_set", { action: "acceptance_set", slug: "abc" })).toThrow(
      "requires: acceptance, if_rev",
    );
    expect(() =>
      assertFields("acceptance_set", {
        action: "acceptance_set",
        slug: "abc",
        acceptance: {},
        if_rev: 1,
      }),
    ).not.toThrow();
    expect(() =>
      assertFields("acceptance_set", {
        action: "acceptance_set",
        slug: "abc",
        acceptance: {},
        if_rev: 1,
        verifier_token_file: "/tmp/x",
      }),
    ).toThrow("does not accept: verifier_token_file");
  });

  test("verifier_check requires slug and verifier_token_file", () => {
    expect(() => assertFields("verifier_check", { action: "verifier_check", slug: "abc" })).toThrow(
      "requires: verifier_token_file",
    );
    expect(() =>
      assertFields("verifier_check", {
        action: "verifier_check",
        slug: "abc",
        verifier_token_file: "/tmp/x",
      }),
    ).not.toThrow();
  });

  test("contract_touch requires slug and accepts repo/commit/range", () => {
    expect(() => assertFields("contract_touch", { action: "contract_touch" })).toThrow(
      "requires: slug",
    );
    expect(() =>
      assertFields("contract_touch", { action: "contract_touch", slug: "abc" }),
    ).not.toThrow();
    expect(() =>
      assertFields("contract_touch", {
        action: "contract_touch",
        slug: "abc",
        repo: "/r",
        commit: "abc123",
        range: "main..HEAD",
      }),
    ).not.toThrow();
    expect(() =>
      assertFields("contract_touch", { action: "contract_touch", slug: "abc", if_rev: 1 }),
    ).toThrow("does not accept: if_rev");
  });

  test("slug_check requires repo and accepts slug/allow", () => {
    expect(() => assertFields("slug_check", { action: "slug_check" })).toThrow("requires: repo");
    expect(() => assertFields("slug_check", { action: "slug_check", repo: "/r" })).not.toThrow();
    expect(() =>
      assertFields("slug_check", {
        action: "slug_check",
        slug: "abc",
        repo: "/r",
        allow: { "f.md:1:abc": "genuine non-slug string" },
      }),
    ).not.toThrow();
    expect(() =>
      assertFields("slug_check", { action: "slug_check", repo: "/r", feedback: "x" }),
    ).toThrow("does not accept: feedback");
  });

  test("cited_by requires paths and rejects unrelated fields", () => {
    expect(() => assertFields("cited_by", { action: "cited_by" })).toThrow("requires: paths");
    expect(() =>
      assertFields("cited_by", { action: "cited_by", paths: ["/a", "/b"] }),
    ).not.toThrow();
    expect(() =>
      assertFields("cited_by", { action: "cited_by", paths: ["/a"], slug: "x" }),
    ).toThrow("does not accept: slug");
  });

  test("sendback requires slug, feedback, round, reason, and fault", () => {
    const full = {
      action: "sendback",
      slug: "abc",
      feedback: "/f/x.md",
      round: 2,
      reason: "other",
      fault: "worker",
    } as const;
    expect(() => assertFields("sendback", full)).not.toThrow();
    for (const missing of ["feedback", "round", "reason", "fault"] as const) {
      const partial: Record<string, unknown> = { ...full };
      delete partial[missing];
      expect(() => assertFields("sendback", partial as typeof full)).toThrow(
        new RegExp(`requires: .*${missing}`),
      );
    }
  });
});

describe("buildArgv", () => {
  test("bare actions", () => {
    expect(buildArgv("render", { action: "render" })).toEqual(["render"]);
    expect(buildArgv("pending_list", { action: "pending_list" })).toEqual(["pending", "list"]);
    expect(buildArgv("prune", { action: "prune", force: true })).toEqual(["prune", "--force"]);
  });

  test("cited_by passes the candidate paths positionally", () => {
    expect(buildArgv("cited_by", { action: "cited_by", paths: ["/a", "/b"] })).toEqual([
      "cited-by",
      "/a",
      "/b",
    ]);
  });

  test("reopen carries --force only when asked", () => {
    expect(buildArgv("reopen", { action: "reopen", slug: "abc" })).toEqual(["reopen", "abc"]);
    expect(buildArgv("reopen", { action: "reopen", slug: "abc", force: true })).toEqual([
      "reopen",
      "abc",
      "--force",
    ]);
  });

  test("obe passes the reason form it was given plus optional flags", () => {
    expect(buildArgv("obe", { action: "obe", slug: "abc", reason: "moot" })).toEqual([
      "obe",
      "abc",
      "--reason",
      "moot",
    ]);
    expect(
      buildArgv("obe", {
        action: "obe",
        slug: "abc",
        reasonFile: "/tmp/r",
        supersededBy: "other-item",
        force: true,
      }),
    ).toEqual([
      "obe",
      "abc",
      "--reason-file",
      "/tmp/r",
      "--superseded-by",
      "other-item",
      "--force",
    ]);
  });

  test("archive passes its optional cutoff and dry-run flags", () => {
    expect(buildArgv("archive", { action: "archive" })).toEqual(["archive"]);
    expect(buildArgv("archive", { action: "archive", older_than: "30d", dry_run: true })).toEqual([
      "archive",
      "--older-than",
      "30d",
      "--dry-run",
    ]);
  });

  test("sendback passes feedback, round, reason and fault as flags", () => {
    const argv = buildArgv("sendback", {
      action: "sendback",
      slug: "abc",
      feedback: "/f/x.md",
      round: 2,
      reason: "over-built",
      fault: "worker",
    });
    expect(argv.slice(0, 6)).toEqual(["sendback", "abc", "--feedback", "/f/x.md", "--round", "2"]);
    expect(argv.slice(6)).toEqual(["--reason", "over-built", "--fault", "worker"]);
  });

  test("flag-carrying actions", () => {
    expect(buildArgv("list", { action: "list", status: "open", raw: true })).toEqual([
      "list",
      "--status",
      "open",
      "--raw",
    ]);
    expect(buildArgv("list", { action: "list" })).toEqual(["list"]);
  });

  test("ready, with and without a prefix", () => {
    // The tool has to cover this: its own guidelines forbid composing a
    // `python3 work_tracker.py ...` bash command for anything the tool does, so
    // an action missing here is one a pi session cannot reach at all.
    expect(buildArgv("ready", { action: "ready" })).toEqual(["ready"]);
    expect(buildArgv("ready", { action: "ready", prefix: "meta-" })).toEqual([
      "ready",
      "--prefix",
      "meta-",
    ]);
    expect(buildArgv("ready", { action: "ready", repo: "agent-toolkit" })).toEqual([
      "ready",
      "--repo",
      "agent-toolkit",
    ]);
    expect(buildArgv("ready", { action: "ready", repo: "" })).toEqual(["ready", "--repo", ""]);
  });

  test("slug actions", () => {
    expect(buildArgv("show", { action: "show", slug: "abc" })).toEqual(["show", "abc"]);
    expect(buildArgv("gate_pass", { action: "gate_pass", slug: "abc" })).toEqual([
      "gate-pass",
      "abc",
    ]);
    expect(
      buildArgv("gate_pass", { action: "gate_pass", slug: "abc", patch: { coverage: {} } }),
    ).toEqual(["gate-pass", "abc", JSON.stringify({ coverage: {} })]);
    expect(buildArgv("run", { action: "run", slug: "abc", command: ["pytest", "-q"] })).toEqual([
      "run",
      "abc",
      "--",
      "pytest",
      "-q",
    ]);
    expect(
      buildArgv("run", {
        action: "run",
        slug: "abc",
        command: ["pytest", "-q"],
        timeout: 60,
      }),
    ).toEqual(["run", "abc", "--timeout", "60", "--", "pytest", "-q"]);
    expect(
      buildArgv("run", {
        action: "run",
        slug: "abc",
        command: ["pytest", "-q"],
        cwd: "/path/to/repo",
      }),
    ).toEqual(["run", "abc", "--cwd", "/path/to/repo", "--", "pytest", "-q"]);
    expect(buildArgv("runs", { action: "runs", slug: "abc" })).toEqual(["runs", "abc"]);
  });

  test("start carries optional force/allowMain/claimedBy flags and keeps cwd as exec option", () => {
    expect(buildArgv("start", { action: "start", slug: "abc" })).toEqual(["start", "abc"]);
    expect(buildArgv("start", { action: "start", slug: "abc", force: true })).toEqual([
      "start",
      "abc",
      "--force",
    ]);
    expect(buildArgv("start", { action: "start", slug: "abc", allowMain: true })).toEqual([
      "start",
      "abc",
      "--allow-main",
    ]);
    expect(buildArgv("start", { action: "start", slug: "abc", claimedBy: "pi" })).toEqual([
      "start",
      "abc",
      "--claimed-by",
      "pi",
    ]);
    expect(
      buildArgv("start", {
        action: "start",
        slug: "abc",
        force: true,
        allowMain: true,
        claimedBy: "pi",
      }),
    ).toEqual(["start", "abc", "--force", "--allow-main", "--claimed-by", "pi"]);
    expect(buildArgv("start", { action: "start", slug: "abc", cwd: "/worktree" })).toEqual([
      "start",
      "abc",
    ]);
  });

  test("worktree action builds argv with flags", () => {
    expect(buildArgv("worktree", { action: "worktree", slug: "abc" })).toEqual(["worktree", "abc"]);
    expect(buildArgv("worktree", { action: "worktree", repo: "/path/to/repo" })).toEqual([
      "worktree",
      "--repo",
      "/path/to/repo",
    ]);
    expect(
      buildArgv("worktree", {
        action: "worktree",
        slug: "abc",
        branch: "feat",
        skipBootstrap: true,
        force: true,
      }),
    ).toEqual(["worktree", "abc", "--branch", "feat", "--skip-bootstrap", "--force"]);
  });

  test("worktree action forwards base", () => {
    expect(() =>
      assertFields("worktree", { action: "worktree", slug: "abc", base: "release-1" }),
    ).not.toThrow();
    expect(buildArgv("worktree", { action: "worktree", slug: "abc", base: "release-1" })).toEqual([
      "worktree",
      "abc",
      "--base",
      "release-1",
    ]);
  });

  test("integration_merge action builds argv with flags", () => {
    expect(buildArgv("integration_merge", { action: "integration_merge", slug: "abc" })).toEqual([
      "integration-merge",
      "abc",
    ]);
    expect(
      buildArgv("integration_merge", {
        action: "integration_merge",
        slug: "abc",
        repo: "/repo",
        branch: "feature-branch",
        push: true,
      }),
    ).toEqual([
      "integration-merge",
      "abc",
      "--repo",
      "/repo",
      "--branch",
      "feature-branch",
      "--push",
    ]);
  });

  test("gate_pass carries an optional verifier token file", () => {
    expect(
      buildArgv("gate_pass", {
        action: "gate_pass",
        slug: "abc",
        patch: { coverage: {} },
        verifier_token_file: "/tmp/abc.token",
      }),
    ).toEqual([
      "gate-pass",
      "abc",
      JSON.stringify({ coverage: {} }),
      "--verifier-token-file",
      "/tmp/abc.token",
    ]);
  });

  test("acceptance_set serializes acceptance and passes if_rev/flags", () => {
    const acceptance = { criteria: [{ text: "t", refs: [] }], independent_verifier: true };
    expect(
      buildArgv("acceptance_set", {
        action: "acceptance_set",
        slug: "abc",
        acceptance,
        if_rev: 7,
      }),
    ).toEqual(["acceptance-set", "abc", JSON.stringify(acceptance), "--if-rev", "7"]);
    expect(
      buildArgv("acceptance_set", {
        action: "acceptance_set",
        slug: "abc",
        acceptance,
        if_rev: 7,
        operator_override: true,
        rotate_token: true,
      }),
    ).toEqual([
      "acceptance-set",
      "abc",
      JSON.stringify(acceptance),
      "--if-rev",
      "7",
      "--operator-override",
      "--rotate-token",
    ]);
  });

  test("verifier_check and contract_touch build argv", () => {
    expect(
      buildArgv("verifier_check", {
        action: "verifier_check",
        slug: "abc",
        verifier_token_file: "/tmp/t",
      }),
    ).toEqual(["verifier-check", "abc", "--verifier-token-file", "/tmp/t"]);
    expect(buildArgv("contract_touch", { action: "contract_touch", slug: "abc" })).toEqual([
      "contract-touch",
      "abc",
    ]);
    expect(
      buildArgv("contract_touch", {
        action: "contract_touch",
        slug: "abc",
        repo: "/repo",
        range: "main..HEAD",
      }),
    ).toEqual(["contract-touch", "abc", "--repo", "/repo", "--range", "main..HEAD"]);
  });

  test("slug_check builds argv with per-finding allows", () => {
    expect(buildArgv("slug_check", { action: "slug_check", repo: "/r" })).toEqual([
      "slug-check",
      "--repo",
      "/r",
    ]);
    expect(
      buildArgv("slug_check", {
        action: "slug_check",
        slug: "abc",
        repo: "/r",
        allow: { "f.md:1:abc": "why", "g.md:2:xyz": "also why" },
      }),
    ).toEqual([
      "slug-check",
      "--slug",
      "abc",
      "--repo",
      "/r",
      "--allow",
      "f.md:1:abc",
      "why",
      "--allow",
      "g.md:2:xyz",
      "also why",
    ]);
  });

  test("patch actions serialize the patch", () => {
    const patch = { id: "abc", summary: "x" };
    expect(buildArgv("update", { action: "update", slug: "abc", patch })).toEqual([
      "update",
      "abc",
      JSON.stringify(patch),
    ]);
    expect(buildArgv("add", { action: "add", patch })).toEqual(["add", JSON.stringify(patch)]);
  });

  test("machine_id repairs only when asked", () => {
    expect(buildArgv("machine_id", { action: "machine_id" })).toEqual(["machine-id"]);
    expect(buildArgv("machine_id", { action: "machine_id", repair: true })).toEqual([
      "machine-id",
      "--repair",
    ]);
  });

  test("backfill_gate applies only when asked", () => {
    expect(buildArgv("backfill_gate", { action: "backfill_gate" })).toEqual(["backfill-gate"]);
    expect(buildArgv("backfill_gate", { action: "backfill_gate", apply: true })).toEqual([
      "backfill-gate",
      "--apply",
    ]);
  });

  test("out-of-scope add carries the reason file and optional related item", () => {
    expect(
      buildArgv("out_of_scope_add", {
        action: "out_of_scope_add",
        slug: "s",
        reasonFile: "/tmp/reason.md",
      }),
    ).toEqual(["out-of-scope", "add", "s", "--reason-file", "/tmp/reason.md"]);
    expect(
      buildArgv("out_of_scope_add", {
        action: "out_of_scope_add",
        slug: "s",
        reasonFile: "/tmp/reason.md",
        secondarySlug: "related",
      }),
    ).toEqual([
      "out-of-scope",
      "add",
      "s",
      "--reason-file",
      "/tmp/reason.md",
      "--related-item",
      "related",
    ]);
  });
});

// Type-surface smoke: these params are construction sites for the exported
// helpers' signatures (WorkTrackerParams) — keeps tsc honest about the
// exported type shape without needing a live Pi session.
const _typeSurface: WorkTrackerParams = { action: "render" };
void _typeSurface;

describe("work_tracker tool identity", () => {
  test("registers as work_tracker and execs work_tracker.py with the new env", async () => {
    let toolDef: any;
    let capturedCommand = "";
    let capturedArgv: string[] = [];
    const mockPi = {
      registerTool: (_def: any) => {
        toolDef = _def;
      },
      exec: async (cmd: string, argv: string[], _options: any) => {
        capturedCommand = cmd;
        capturedArgv = argv;
        return { code: 0, stdout: "ok", stderr: "" };
      },
    } as any;
    workTrackerExtension(mockPi);

    expect(toolDef.name).toBe("work_tracker");
    expect(toolDef.description).toContain("work_tracker");
    await toolDef.execute("call-0", { action: "render" }, undefined, undefined, undefined);
    expect(capturedCommand).toBe("env");
    expect(capturedArgv).toEqual([
      "WORK_TRACKER_AGENT=1",
      "python3",
      expect.stringContaining("work_tracker.py"),
      "render",
    ]);
  });
});

describe("workTrackerExtension execute", () => {
  test("start accepts explicit cwd and passes it to pi.exec", async () => {
    let capturedOptions: any;
    let capturedArgv: string[] = [];
    let toolDef: any;
    const mockPi = {
      registerTool: (_def: any) => {
        toolDef = _def;
      },
      exec: async (_cmd: string, argv: string[], options: any) => {
        capturedArgv = argv;
        capturedOptions = options;
        return { code: 0, stdout: "ok", stderr: "" };
      },
    } as any;
    workTrackerExtension(mockPi);

    const mockCtx = {
      cwd: "/launch/dir",
      sessionManager: {
        getBranch: () => [{ type: "custom", customType: "cwd-change", data: { cwd: "/tmp" } }],
      },
    } as any;

    await toolDef.execute(
      "call-0",
      { action: "start", slug: "abc", cwd: "/worktree" },
      undefined,
      undefined,
      mockCtx,
    );
    expect(capturedOptions.cwd).toBe("/worktree");
    expect(capturedArgv).not.toContain("/worktree");
  });

  test("passes restored cwd from branch to pi.exec", async () => {
    let capturedOptions: any;
    let toolDef: any;
    const mockPi = {
      registerTool: (_def: any) => {
        toolDef = _def;
      },
      exec: async (_cmd: string, _argv: string[], options: any) => {
        capturedOptions = options;
        return { code: 0, stdout: "ok", stderr: "" };
      },
    } as any;
    workTrackerExtension(mockPi);

    const mockCtx = {
      cwd: "/launch/dir",
      sessionManager: {
        getBranch: () => [{ type: "custom", customType: "cwd-change", data: { cwd: "/tmp" } }],
      },
    } as any;

    await toolDef.execute("call-1", { action: "render" }, undefined, undefined, mockCtx);
    expect(capturedOptions.cwd).toBe("/tmp");
  });

  test("falls back to ctx.cwd when branch has no cwd-change entries", async () => {
    let capturedOptions: any;
    let toolDef: any;
    const mockPi = {
      registerTool: (_def: any) => {
        toolDef = _def;
      },
      exec: async (_cmd: string, _argv: string[], options: any) => {
        capturedOptions = options;
        return { code: 0, stdout: "ok", stderr: "" };
      },
    } as any;
    workTrackerExtension(mockPi);

    const mockCtx = {
      cwd: "/launch/dir",
      sessionManager: {
        getBranch: () => [],
      },
    } as any;

    await toolDef.execute("call-2", { action: "render" }, undefined, undefined, mockCtx);
    expect(capturedOptions.cwd).toBe("/launch/dir");
  });

  test("cited_by returns the report on a non-zero exit instead of throwing", async () => {
    let toolDef: any;
    const mockPi = {
      registerTool: (_def: any) => {
        toolDef = _def;
      },
      exec: async () => ({
        code: 1,
        stdout: "/evidence/a.txt\n  open-item open\n",
        stderr: "",
      }),
    } as any;
    workTrackerExtension(mockPi);

    const result = await toolDef.execute(
      "call-3",
      { action: "cited_by", paths: ["/evidence/a.txt"] },
      undefined,
      undefined,
      undefined,
    );
    expect(result.content[0].text).toContain("/evidence/a.txt");
    expect(result.content[0].text).toContain("open-item open");
  });
});

describe("workTrackerExtension failure output", () => {
  test("a failed run shows stdout then stderr, and keeps the fallbacks", async () => {
    let toolDef: any;
    let result = { code: 0, stdout: "", stderr: "" };
    const mockPi = {
      registerTool: (def: any) => {
        toolDef = def;
      },
      exec: async () => result,
    } as any;
    workTrackerExtension(mockPi);

    const run = () => toolDef.execute("c", { action: "render" }, undefined, undefined, undefined);

    const stdout = "refreshed dashboard\n";
    const stderr =
      "[work_tracker] next: reopen the closed blocker\n[work_tracker] reason=closed-blocker\n";
    result = { code: 1, stdout, stderr };
    await expect(run()).rejects.toThrow(new Error(`${stdout}\n\n${stderr}`));

    result = { code: 2, stdout: "partial stdout", stderr: "" };
    await expect(run()).rejects.toThrow(new Error("partial stdout"));

    result = { code: 2, stdout: "", stderr: "only stderr" };
    await expect(run()).rejects.toThrow(new Error("only stderr"));

    result = { code: 2, stdout: "", stderr: "" };
    await expect(run()).rejects.toThrow(new Error("work_tracker.py exited 2"));

    result = { code: 0, stdout: "ok", stderr: "warning" };
    const success = await run();
    expect(success.content[0].text).toBe("ok\n\nwarning");
  });

  test("cited_by exit 2 and 75 are errors, not answers", async () => {
    let toolDef: any;
    let result = { code: 0, stdout: "", stderr: "" };
    const mockPi = {
      registerTool: (def: any) => {
        toolDef = def;
      },
      exec: async () => result,
    } as any;
    workTrackerExtension(mockPi);

    const run = () =>
      toolDef.execute(
        "c",
        { action: "cited_by", paths: ["/evidence/a.txt"] },
        undefined,
        undefined,
        undefined,
      );

    const storeErr = "[cited-by] store unreadable; delete nothing.\n";
    result = { code: 2, stdout: "", stderr: storeErr };
    await expect(run()).rejects.toThrow(new Error(storeErr));

    const lockErr =
      "[work_tracker] next: stop, report the refusal, and rerun once the migration ends\n" +
      "[work_tracker] reason=migration-lock\n";
    result = { code: 75, stdout: "", stderr: lockErr };
    await expect(run()).rejects.toThrow(new Error(lockErr));
  });
});

describe("work_tracker tool in a foreman worker session", () => {
  async function runAs(
    worker: string | undefined,
    action: string,
    guard: { code: number; stdout: string },
  ): Promise<{ calls: string[][]; error: unknown }> {
    const saved = process.env.AGENT_TOOLKIT_WORKER;
    if (worker === undefined) delete process.env.AGENT_TOOLKIT_WORKER;
    else process.env.AGENT_TOOLKIT_WORKER = worker;
    const calls: string[][] = [];
    let toolDef: any;
    const mockPi = {
      registerTool: (def: any) => {
        toolDef = def;
      },
      exec: async (cmd: string, argv: string[]) => {
        calls.push([cmd, ...argv]);
        if (cmd === "python3") return { ...guard, stderr: "" };
        return { code: 0, stdout: "ok", stderr: "" };
      },
    } as any;
    workTrackerExtension(mockPi);
    let error: unknown;
    try {
      const params =
        action === "obe" ? { action, slug: "atk-x", reason: "gone" } : { action, slug: "atk-x" };
      await toolDef.execute("c", params, undefined, undefined, undefined);
    } catch (err) {
      error = err;
    } finally {
      if (saved === undefined) delete process.env.AGENT_TOOLKIT_WORKER;
      else process.env.AGENT_TOOLKIT_WORKER = saved;
    }
    return { calls, error };
  }

  const deny = { code: 0, stdout: JSON.stringify({ decision: "deny", reason: "blocked" }) };
  const allow = { code: 0, stdout: JSON.stringify({ decision: "allow" }) };

  test("a denied lifecycle action never reaches the tracker", async () => {
    const { calls, error } = await runAs("atk-x", "obe", deny);
    expect(error).toBeInstanceOf(Error);
    expect(calls.length).toBe(1);
    expect(calls[0]!.at(-1)).toMatch(/^work_tracker\.py obe atk-x /);
  });

  test("an allowed action runs, and a guard failure refuses", async () => {
    expect((await runAs("atk-x", "show", allow)).calls.length).toBe(2);
    const failed = await runAs("atk-x", "show", { code: 1, stdout: "" });
    expect(failed.error).toBeInstanceOf(Error);
    expect(failed.calls.length).toBe(1);
  });

  test("an interactive session does not consult the guard", async () => {
    const { calls, error } = await runAs(undefined, "obe", deny);
    expect(error).toBeUndefined();
    expect(calls.length).toBe(1);
    expect(calls[0]![0]).toBe("env");
  });
});
