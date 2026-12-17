import { describe, expect, test } from "./helpers/tap";
import adversarialReviewExtension, {
  assertFields,
  buildArgv,
  buildEnvPrefix,
} from "../extensions/adversarial-review-tool";

describe("assertFields", () => {
  test("detect takes nothing", () => {
    expect(() => assertFields("detect", { action: "detect" })).not.toThrow();
  });

  test("detect accepts optional mode: text-only or grounded", () => {
    expect(() => assertFields("detect", { action: "detect", mode: "grounded" })).not.toThrow();
    expect(() => assertFields("detect", { action: "detect", mode: "text-only" })).not.toThrow();
  });

  test("detect rejects unknown mode", () => {
    expect(() => assertFields("detect", { action: "detect", mode: "invalid" as any })).toThrow(
      /mode must be "text-only" or "grounded"/,
    );
    expect(() => assertFields("detect", { action: "detect", mode: "" as any })).toThrow(
      /mode must be "text-only" or "grounded"/,
    );
  });

  test("other actions reject mode", () => {
    expect(() =>
      assertFields("review", { action: "review", planFile: "/tmp/p.md", mode: "grounded" as any }),
    ).toThrow(/does not accept: mode/);
    expect(() => assertFields("probe", { action: "probe", mode: "grounded" as any })).toThrow(
      /does not accept: mode/,
    );
    expect(() =>
      assertFields("bind-notes", {
        action: "bind-notes",
        planFile: "/tmp/p.md",
        mode: "grounded" as any,
      }),
    ).toThrow(/does not accept: mode/);
    expect(() =>
      assertFields("check-notes", {
        action: "check-notes",
        planFile: "/tmp/p.md",
        mode: "grounded" as any,
      }),
    ).toThrow(/does not accept: mode/);
  });

  test("detect refuses review's fields", () => {
    expect(() => assertFields("detect", { action: "detect", planFile: "/tmp/p.md" })).toThrow(
      /does not accept: planFile/,
    );
    expect(() => assertFields("detect", { action: "detect", modelIndex: 0 })).toThrow(
      /does not accept: modelIndex/,
    );
  });

  test("review requires planFile when diff is absent", () => {
    expect(() => assertFields("review", { action: "review" })).toThrow(/requires: planFile/);
  });

  test("review accepts diff: true without planFile", () => {
    expect(() => assertFields("review", { action: "review", diff: true })).not.toThrow();
  });

  test("review rejects both diff: true and planFile", () => {
    expect(() =>
      assertFields("review", { action: "review", diff: true, planFile: "/tmp/p.md" }),
    ).toThrow(/diff reviews the staged diff; do not also pass planFile/);
  });

  test("review accepts diffPaths with diff: true", () => {
    expect(() =>
      assertFields("review", { action: "review", diff: true, diffPaths: ["src/", ":!test/"] }),
    ).not.toThrow();
  });

  test("review accepts spec with diff: true", () => {
    expect(() =>
      assertFields("review", { action: "review", diff: true, spec: "/tmp/spec.md" }),
    ).not.toThrow();
  });

  test("spec requires diff: true", () => {
    expect(() =>
      assertFields("review", { action: "review", planFile: "/tmp/p.md", spec: "/tmp/spec.md" }),
    ).toThrow(/spec only applies with diff: true/);
  });

  test("spec must not be empty", () => {
    expect(() => assertFields("review", { action: "review", diff: true, spec: "  " })).toThrow(
      /spec must not be empty/,
    );
  });

  test("diffPaths requires diff: true", () => {
    expect(() =>
      assertFields("review", { action: "review", planFile: "/tmp/p.md", diffPaths: ["src/"] }),
    ).toThrow(/diffPaths only applies with diff: true/);
  });

  test("diffPaths must be a non-empty array of non-empty strings", () => {
    expect(() => assertFields("review", { action: "review", diff: true, diffPaths: [] })).toThrow(
      /diffPaths must not be empty/,
    );
    expect(() =>
      assertFields("review", { action: "review", diff: true, diffPaths: ["  "] }),
    ).toThrow(/diffPaths pathspec must not be empty/);
  });

  test("review accepts excludeBackend with known backend(s)", () => {
    expect(() =>
      assertFields("review", { action: "review", diff: true, excludeBackend: "pi" }),
    ).not.toThrow();
    expect(() =>
      assertFields("review", { action: "review", diff: true, excludeBackend: "pi, codex" }),
    ).not.toThrow();
  });

  test("excludeBackend rejects unknown backend", () => {
    expect(() =>
      assertFields("review", { action: "review", diff: true, excludeBackend: "bogus" }),
    ).toThrow(/known backends/);
  });

  test("excludeBackend rejects combination with backend", () => {
    expect(() =>
      assertFields("review", {
        action: "review",
        diff: true,
        backend: "codex",
        excludeBackend: "pi",
      }),
    ).toThrow(/excludeBackend cannot be combined with backend/);
  });

  test("review accepts promptOnly", () => {
    expect(() =>
      assertFields("review", { action: "review", diff: true, promptOnly: true }),
    ).not.toThrow();
    expect(() =>
      assertFields("review", { action: "review", planFile: "/tmp/p.md", promptOnly: true }),
    ).not.toThrow();
  });

  test("review accepts its optional fields", () => {
    expect(() =>
      assertFields("review", {
        action: "review",
        planFile: "/tmp/p.md",
        backend: "agy",
        focusFile: "/tmp/p-focus.md",
        modelIndex: 2,
        runId: "loop-1",
      }),
    ).not.toThrow();
  });

  test("runId must not be empty", () => {
    expect(() =>
      assertFields("review", { action: "review", planFile: "/tmp/p.md", runId: "  " }),
    ).toThrow(/runId must not be empty/);
  });

  test("an empty planFile is not a path", () => {
    expect(() => assertFields("review", { action: "review", planFile: "  " })).toThrow(
      /planFile must not be empty/,
    );
  });

  test("modelIndex must be a non-negative integer", () => {
    // The script treats it as a 0-based pool index and hard-errors on an
    // out-of-range value, so a negative or fractional one is never valid.
    for (const bad of [-1, 1.5]) {
      expect(() =>
        assertFields("review", { action: "review", planFile: "/tmp/p.md", modelIndex: bad }),
      ).toThrow(/modelIndex must be a non-negative integer/);
    }
  });

  test("modelIndex 0 is valid and not treated as absent", () => {
    // Round 1 of the rotation is index 0; a falsy-check would drop it.
    expect(() =>
      assertFields("review", { action: "review", planFile: "/tmp/p.md", modelIndex: 0 }),
    ).not.toThrow();
  });

  test("model requires exactly one known backend", () => {
    // The script's override is per-backend (no global model var), so a model
    // with no backend would silently do nothing — reject it up front. A
    // comma-list of backends can't target one model either.
    expect(() =>
      assertFields("review", { action: "review", planFile: "/tmp/p.md", model: "gpt-5" }),
    ).toThrow(/model requires/);
    expect(() =>
      assertFields("review", {
        action: "review",
        planFile: "/tmp/p.md",
        backend: "codex,agy",
        model: "gpt-5",
      }),
    ).toThrow(/single backend/);
    expect(() =>
      assertFields("review", {
        action: "review",
        planFile: "/tmp/p.md",
        backend: "agy",
        model: "Gemini 3.7 Pro (High)",
      }),
    ).not.toThrow();
  });

  test("backend must name only known backends", () => {
    // Arbitrary names would otherwise be turned into arbitrary
    // ADVERSARIAL_REVIEW_<NAME>_* env vars the script silently ignores.
    expect(() =>
      assertFields("review", { action: "review", planFile: "/tmp/p.md", backend: "bogus" }),
    ).toThrow(/known backends/);
    expect(() =>
      assertFields("review", { action: "review", planFile: "/tmp/p.md", backend: "codex,bogus" }),
    ).toThrow(/unknown/);
    // A comma list of known backends is valid (script tries them in order).
    expect(() =>
      assertFields("review", { action: "review", planFile: "/tmp/p.md", backend: "codex,agy" }),
    ).not.toThrow();
  });

  test("model and modelIndex are mutually exclusive", () => {
    // An explicit --model-index selects the model pool over
    // ADVERSARIAL_REVIEW_<BACKEND>_MODEL, silently replacing the pinned model.
    expect(() =>
      assertFields("review", {
        action: "review",
        planFile: "/tmp/p.md",
        backend: "agy",
        model: "Gemini 3.7 Pro (High)",
        modelIndex: 0,
      }),
    ).toThrow(/mutually exclusive/);
  });

  test("model must not be empty", () => {
    expect(() =>
      assertFields("review", {
        action: "review",
        planFile: "/tmp/p.md",
        backend: "agy",
        model: "  ",
      }),
    ).toThrow(/model must not be empty/);
  });

  test("timeoutSeconds is accepted on review", () => {
    expect(() =>
      assertFields("review", { action: "review", planFile: "/tmp/p.md", timeoutSeconds: 300 }),
    ).not.toThrow();
  });
});

describe("buildArgv", () => {
  test("detect", () => {
    expect(buildArgv("detect", { action: "detect" })).toEqual(["detect"]);
  });

  test("detect passes optional mode flag", () => {
    expect(buildArgv("detect", { action: "detect", mode: "grounded" })).toEqual([
      "detect",
      "--mode",
      "grounded",
    ]);
    expect(buildArgv("detect", { action: "detect", mode: "text-only" })).toEqual([
      "detect",
      "--mode",
      "text-only",
    ]);
  });

  test("review with only a plan file", () => {
    expect(buildArgv("review", { action: "review", planFile: "/tmp/p.md" })).toEqual([
      "review",
      "/tmp/p.md",
    ]);
  });

  test("review passes every optional flag", () => {
    expect(
      buildArgv("review", {
        action: "review",
        planFile: "/tmp/p.md",
        backend: "opencode",
        dir: "/workspace/project",
        textOnly: true,
        focusFile: "/tmp/p-focus.md",
        modelIndex: 2,
      }),
    ).toEqual([
      "review",
      "/tmp/p.md",
      "--backend",
      "opencode",
      "--dir",
      "/workspace/project",
      "--text-only",
      "--focus-file",
      "/tmp/p-focus.md",
      "--model-index",
      "2",
    ]);
  });

  test("modelIndex 0 is still passed", () => {
    // Round 1 is index 0. A truthiness test here would silently skip the
    // flag and fall back to the single-model override instead of the pool.
    expect(buildArgv("review", { action: "review", planFile: "/tmp/p.md", modelIndex: 0 })).toEqual(
      ["review", "/tmp/p.md", "--model-index", "0"],
    );
  });

  test("review passes runId through as --run-id", () => {
    expect(
      buildArgv("review", { action: "review", planFile: "/tmp/p.md", runId: "loop-1" }),
    ).toEqual(["review", "/tmp/p.md", "--run-id", "loop-1"]);
  });

  test("review with diff: true emits --diff instead of planFile", () => {
    expect(
      buildArgv("review", {
        action: "review",
        diff: true,
        dir: "/workspace/project",
        runId: "rd-1",
      }),
    ).toEqual(["review", "--diff", "--dir", "/workspace/project", "--run-id", "rd-1"]);
  });

  test("review with authorModel emits one --author-model", () => {
    // The typed model id travels as one argv element: model ids carry spaces
    // and parentheses ("Gemini 3.8 Flash (High)"), which must not be split.
    expect(
      buildArgv("review", {
        action: "review",
        diff: true,
        authorModel: "Gemini 3.8 Flash (High)",
      }),
    ).toEqual(["review", "--diff", "--author-model", "Gemini 3.8 Flash (High)"]);
  });

  test("omitting authorModel emits no flag at all", () => {
    // Every existing argv assertion in this file omits it and still passes
    // unchanged; this pins the absence directly.
    expect(
      buildArgv("review", { action: "review", diff: true, runId: "rd-plain" }).includes(
        "--author-model",
      ),
    ).toBe(false);
  });

  test("authorModel rejects an empty id", () => {
    expect(() =>
      assertFields("review", { action: "review", diff: true, authorModel: "   " }),
    ).toThrow(/authorModel must not be empty/);
  });

  test("authorModel composes with backend and modelIndex", () => {
    // Unlike excludeBackend, the author family is not a backend pin, so both
    // can be in force at once.
    expect(() =>
      assertFields("review", {
        action: "review",
        diff: true,
        authorModel: "claude-sonnet-4.5",
        backend: "copilot",
        modelIndex: 0,
      }),
    ).not.toThrow();
  });

  test("review with excludeBackend emits repeatable --exclude-backend", () => {
    expect(
      buildArgv("review", {
        action: "review",
        diff: true,
        excludeBackend: "pi, codex",
      }),
    ).toEqual(["review", "--diff", "--exclude-backend", "pi", "--exclude-backend", "codex"]);
  });

  test("review with spec emits --spec", () => {
    expect(buildArgv("review", { action: "review", diff: true, spec: "/tmp/spec.md" })).toEqual([
      "review",
      "--diff",
      "--spec",
      "/tmp/spec.md",
    ]);
  });

  test("review with diffPaths emits repeatable --diff-path", () => {
    expect(
      buildArgv("review", {
        action: "review",
        diff: true,
        diffPaths: [".", ":!*.tmpl"],
      }),
    ).toEqual(["review", "--diff", "--diff-path", ".", "--diff-path", ":!*.tmpl"]);
  });

  test("review with promptOnly: true emits --prompt-only", () => {
    expect(
      buildArgv("review", {
        action: "review",
        diff: true,
        promptOnly: true,
      }),
    ).toEqual(["review", "--diff", "--prompt-only"]);
  });
});

describe("critique-notes binding actions", () => {
  for (const action of ["bind-notes", "check-notes"] as const) {
    test(`${action} requires planFile`, () => {
      expect(() => assertFields(action, { action })).toThrow(/requires: planFile/);
    });

    test(`${action} accepts only planFile`, () => {
      expect(() => assertFields(action, { action, planFile: "/tmp/p.md" })).not.toThrow();
      expect(() =>
        assertFields(action, { action, planFile: "/tmp/p.md", runId: "loop-1" }),
      ).toThrow(/does not accept: runId/);
    });

    test(`${action} argv is the subcommand and the path`, () => {
      expect(buildArgv(action, { action, planFile: "/tmp/p.md" })).toEqual([action, "/tmp/p.md"]);
    });
  }
});

describe("buildEnvPrefix", () => {
  test("no model/timeout -> empty", () => {
    expect(buildEnvPrefix({ action: "review", planFile: "/tmp/p.md" })).toEqual([]);
  });

  test("model needs backend -> backend-specific var", () => {
    // The backend name is upper-cased into the env var.
    expect(
      buildEnvPrefix({
        action: "review",
        planFile: "/tmp/p.md",
        backend: "agy",
        model: "Gemini 3.7 Pro (High)",
      }),
    ).toEqual(["ADVERSARIAL_REVIEW_AGY_MODEL=Gemini 3.7 Pro (High)"]);
  });

  test("timeout alone -> global var, clamped to ceiling", () => {
    expect(
      buildEnvPrefix({ action: "review", planFile: "/tmp/p.md", timeoutSeconds: 900 }),
    ).toEqual(["ADVERSARIAL_REVIEW_TIMEOUT_SECONDS=600"]);
  });

  test("timeout with backend -> per-backend var", () => {
    expect(
      buildEnvPrefix({
        action: "review",
        planFile: "/tmp/p.md",
        backend: "pi",
        timeoutSeconds: 120,
      }),
    ).toEqual(["ADVERSARIAL_REVIEW_PI_TIMEOUT_SECONDS=120"]);
  });

  test("timeout floored at 1 (non-positive isn't silently dropped)", () => {
    expect(buildEnvPrefix({ action: "review", planFile: "/tmp/p.md", timeoutSeconds: 0 })).toEqual([
      "ADVERSARIAL_REVIEW_TIMEOUT_SECONDS=1",
    ]);
  });

  test("model and timeout combine", () => {
    expect(
      buildEnvPrefix({
        action: "review",
        planFile: "/tmp/p.md",
        backend: "opencode",
        model: "opencode-go/glm-5.2",
        timeoutSeconds: 450,
      }),
    ).toEqual([
      "ADVERSARIAL_REVIEW_OPENCODE_MODEL=opencode-go/glm-5.2",
      "ADVERSARIAL_REVIEW_OPENCODE_TIMEOUT_SECONDS=450",
    ]);
  });

  test("timeout with a backend list -> per-backend timeout vars", () => {
    // The script tries a comma list in order, so each listed backend gets its
    // own per-backend timeout override.
    expect(
      buildEnvPrefix({
        action: "review",
        planFile: "/tmp/p.md",
        backend: "codex,agy",
        timeoutSeconds: 120,
      }),
    ).toEqual([
      "ADVERSARIAL_REVIEW_CODEX_TIMEOUT_SECONDS=120",
      "ADVERSARIAL_REVIEW_AGY_TIMEOUT_SECONDS=120",
    ]);
  });

  test("model with a backend list -> no malformed model var", () => {
    // assertFields blocks this combo, but buildEnvPrefix must stay safe: it
    // must never emit ADVERSARIAL_REVIEW_CODEX,AGY_MODEL (a garbage variable).
    expect(
      buildEnvPrefix({
        action: "review",
        planFile: "/tmp/p.md",
        backend: "codex,agy",
        model: "gpt-5",
      }),
    ).toEqual([]);
  });
});

describe("adversarialReviewExtension execute", () => {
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
    adversarialReviewExtension(mockPi);

    const mockCtx = {
      cwd: "/launch/dir",
      sessionManager: {
        getBranch: () => [{ type: "custom", customType: "cwd-change", data: { cwd: "/tmp" } }],
      },
    } as any;

    await toolDef.execute("call-1", { action: "detect" }, undefined, undefined, mockCtx);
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
    adversarialReviewExtension(mockPi);

    const mockCtx = {
      cwd: "/launch/dir",
      sessionManager: {
        getBranch: () => [],
      },
    } as any;

    await toolDef.execute("call-2", { action: "detect" }, undefined, undefined, mockCtx);
    expect(capturedOptions.cwd).toBe("/launch/dir");
  });

  test("model+timeout route through the `env` coreutil as a prefix", async () => {
    let capturedCmd: string | undefined;
    let capturedArgs: string[] | undefined;
    let toolDef: any;
    const mockPi = {
      registerTool: (_def: any) => {
        toolDef = _def;
      },
      exec: async (cmd: string, argv: string[], _options: any) => {
        capturedCmd = cmd;
        capturedArgs = argv;
        return { code: 0, stdout: "ok", stderr: "" };
      },
    } as any;
    adversarialReviewExtension(mockPi);

    const mockCtx = {
      cwd: "/launch/dir",
      sessionManager: { getBranch: () => [] },
    } as any;

    await toolDef.execute(
      "call-3",
      {
        action: "review",
        planFile: "/tmp/p.md",
        backend: "agy",
        model: "Gemini 3.7 Pro (High)",
        timeoutSeconds: 300,
      },
      undefined,
      undefined,
      mockCtx,
    );
    // pi.exec has no `env` option, so env is delivered via the `env` command.
    expect(capturedCmd).toBe("env");
    expect(capturedArgs).toContain("ADVERSARIAL_REVIEW_AGY_MODEL=Gemini 3.7 Pro (High)");
    expect(capturedArgs).toContain("ADVERSARIAL_REVIEW_AGY_TIMEOUT_SECONDS=300");
    expect(capturedArgs).toContain("python3");
    expect(capturedArgs).toContain("review");
    expect(capturedArgs).toContain("/tmp/p.md");
  });

  test("no model/timeout keeps the plain python3 invocation (no `env`)", async () => {
    let capturedCmd: string | undefined;
    let toolDef: any;
    const mockPi = {
      registerTool: (_def: any) => {
        toolDef = _def;
      },
      exec: async (cmd: string, _argv: string[], _options: any) => {
        capturedCmd = cmd;
        return { code: 0, stdout: "ok", stderr: "" };
      },
    } as any;
    adversarialReviewExtension(mockPi);
    const mockCtx = {
      cwd: "/launch/dir",
      sessionManager: { getBranch: () => [] },
    } as any;
    await toolDef.execute("call-4", { action: "detect" }, undefined, undefined, mockCtx);
    expect(capturedCmd).toBe("python3");
  });

  test("detect passes mode flag to adversarial_review.py via pi.exec", async () => {
    let capturedCmd: string | undefined;
    let capturedArgs: string[] | undefined;
    let toolDef: any;
    const mockPi = {
      registerTool: (_def: any) => {
        toolDef = _def;
      },
      exec: async (cmd: string, argv: string[]) => {
        capturedCmd = cmd;
        capturedArgs = argv;
        return { code: 0, stdout: '{"backends": []}', stderr: "" };
      },
    } as any;
    adversarialReviewExtension(mockPi);

    await toolDef.execute(
      "call-detect-mode",
      { action: "detect", mode: "grounded" },
      undefined,
      undefined,
      { cwd: "/tmp" },
    );

    expect(capturedCmd).toBe("python3");
    expect(capturedArgs).toContain("detect");
    const modeIdx = capturedArgs!.indexOf("--mode");
    expect(modeIdx).toBeGreaterThan(-1);
    expect(capturedArgs![modeIdx + 1]).toBe("grounded");
  });
});

describe("session author model", () => {
  const SESSION_MODEL = { provider: "opencode-go", id: "deepseek-v4.1-flash" };

  function setup() {
    let toolDef: any;
    let capturedArgs: string[] = [];
    const mockPi = {
      registerTool: (def: any) => {
        toolDef = def;
      },
      exec: async (_cmd: string, argv: string[], _options: any) => {
        capturedArgs = argv;
        return { code: 0, stdout: "ok", stderr: "" };
      },
    } as any;
    adversarialReviewExtension(mockPi);
    const run = async (params: Record<string, unknown>, ctx: any) => {
      await toolDef.execute("call-author-model", params, undefined, undefined, ctx);
      return capturedArgs;
    };
    return { run };
  }

  test("review uses the session model as authorModel when known, else forwards the supplied one", async () => {
    const { run } = setup();
    const knownArgs = await run(
      { action: "review", planFile: "/tmp/p.md", authorModel: "claude-sonnet-4-5" },
      { cwd: "/tmp", model: SESSION_MODEL, sessionManager: { getBranch: () => [] } },
    );
    const knownIdx = knownArgs.indexOf("--author-model");
    expect(knownIdx).toBeGreaterThan(-1);
    expect(knownArgs[knownIdx + 1]).toBe("deepseek-v4.1-flash");

    const noModelArgs = await run(
      { action: "review", planFile: "/tmp/p.md", authorModel: "claude-sonnet-4-5" },
      { cwd: "/tmp", sessionManager: { getBranch: () => [] } },
    );
    const noModelIdx = noModelArgs.indexOf("--author-model");
    expect(noModelIdx).toBeGreaterThan(-1);
    expect(noModelArgs[noModelIdx + 1]).toBe("claude-sonnet-4-5");
  });
});

describe("probe action", () => {
  test("probe takes no required fields", () => {
    expect(() => assertFields("probe", { action: "probe" })).not.toThrow();
  });

  test("probe accepts backend (list), model with one backend, and timeoutSeconds", () => {
    expect(() => assertFields("probe", { action: "probe", backend: "codex,agy" })).not.toThrow();
    expect(() =>
      assertFields("probe", { action: "probe", backend: "codex", model: "o3" }),
    ).not.toThrow();
    expect(() => assertFields("probe", { action: "probe", timeoutSeconds: 30 })).not.toThrow();
  });

  test("probe refuses review-only fields", () => {
    for (const [field, value] of [
      ["planFile", "/tmp/p.md"],
      ["modelIndex", 0],
      ["runId", "loop-1"],
      ["focusFile", "/tmp/f.md"],
      ["dir", "/tmp"],
      ["textOnly", true],
    ] as const) {
      expect(() => assertFields("probe", { action: "probe", [field]: value })).toThrow(
        new RegExp(`does not accept: ${field}`),
      );
    }
  });

  test("probe model still needs exactly one backend", () => {
    expect(() => assertFields("probe", { action: "probe", model: "o3" })).toThrow(
      /model requires a single backend/,
    );
  });

  test("probe rejects unknown backends", () => {
    expect(() => assertFields("probe", { action: "probe", backend: "codex,nope" })).toThrow(
      /unknown: nope/,
    );
  });

  test("a backend that parses to an empty list is rejected on every action", () => {
    for (const backend of [",", " ", " , "]) {
      expect(() => assertFields("probe", { action: "probe", backend })).toThrow(
        /backend must name at least one backend/,
      );
      expect(() =>
        assertFields("review", { action: "review", planFile: "/tmp/p.md", backend }),
      ).toThrow(/backend must name at least one backend/);
    }
  });

  test("probe argv mirrors `adversarial_review.py probe [--backend LIST]`", () => {
    expect(buildArgv("probe", { action: "probe" })).toEqual(["probe"]);
    expect(buildArgv("probe", { action: "probe", backend: "codex,agy" })).toEqual([
      "probe",
      "--backend",
      "codex,agy",
    ]);
  });

  test("probe model and timeout route through env like review", () => {
    expect(
      buildEnvPrefix({ action: "probe", backend: "agy", model: "m1", timeoutSeconds: 45 }),
    ).toEqual(["ADVERSARIAL_REVIEW_AGY_MODEL=m1", "ADVERSARIAL_REVIEW_AGY_TIMEOUT_SECONDS=45"]);
  });
});

describe("probe execute", () => {
  function setup(result: { code: number; stdout: string; stderr: string }) {
    let toolDef: any;
    let capturedArgs: string[] = [];
    const mockPi = {
      registerTool: (def: any) => {
        toolDef = def;
      },
      exec: async (_cmd: string, argv: string[], _options: any) => {
        capturedArgs = argv;
        return result;
      },
    } as any;
    adversarialReviewExtension(mockPi);
    const ctx = { cwd: "/launch/dir", sessionManager: { getBranch: () => [] } } as any;
    const run = (params: Record<string, unknown>) =>
      toolDef.execute("call-p", { action: "probe", ...params }, undefined, undefined, ctx);
    return { run, args: () => capturedArgs };
  }

  const report = (probes: unknown[]) => JSON.stringify({ probes }, null, 2);
  const ok = { backend: "codex", config: "pool", index: 0, model: "a", status: "ok" };
  const bad = {
    backend: "codex",
    config: "pool",
    index: 1,
    model: "b",
    status: "unavailable",
    detail: "boom",
  };
  const missing = { backend: "agy", status: "not_installed" };

  test("exit 1 with an unavailable model returns the report, not an error", async () => {
    const stdout = report([ok, bad, missing]);
    const { run, args } = setup({ code: 1, stdout, stderr: "" });
    const result = await run({ backend: "codex,agy" });
    expect(args()).toContain("probe");
    expect(result.content[0]).toEqual({ type: "text", text: stdout });
    expect(result.content[1].text).toBe("probe: 1 ok, 1 unavailable, 1 not installed");
    expect(result.details).toMatchObject({
      exitCode: 1,
      ok: 1,
      unavailable: 1,
      notInstalled: 1,
    });
  });

  test("stderr warnings get their own block after the summary, never inside the JSON", async () => {
    const stdout = report([ok]);
    const stderr =
      "[adversarial_review] warning: model family 'kimi' appears in more than one backend";
    const { run } = setup({ code: 0, stdout, stderr });
    const result = await run({});
    expect(result.content).toHaveLength(3);
    expect(result.content[0]).toEqual({ type: "text", text: stdout });
    expect(result.content[1].text).toMatch(/^probe: 1 ok, /);
    expect(result.content[2]).toEqual({ type: "text", text: stderr });
  });

  test("exit 0 still carries counts, including a report that tested nothing", async () => {
    const { run } = setup({ code: 0, stdout: report([missing]), stderr: "" });
    const result = await run({});
    expect(result.content[1].text).toBe("probe: 0 ok, 0 unavailable, 1 not installed");
    expect(result.details).toMatchObject({ exitCode: 0, ok: 0, notInstalled: 1 });
  });

  test("exit 0 with unparseable stdout is returned without a summary", async () => {
    const { run } = setup({ code: 0, stdout: "not json", stderr: "" });
    const result = await run({});
    expect(result.content).toHaveLength(1);
    expect(result.content[0].text).toBe("not json");
  });

  for (const [name, stdout] of [
    ["non-JSON stdout", "Traceback: boom"],
    ["JSON without probes", JSON.stringify({ other: [] })],
    ["an empty probes array", report([])],
    ["no unavailable entry", report([ok])],
    ["an entry with an unknown status", report([bad, { backend: "agy", status: "weird" }])],
    ["an entry missing its backend", report([bad, { status: "ok" }])],
  ] as const) {
    test(`exit 1 with ${name} still throws`, async () => {
      const { run } = setup({ code: 1, stdout, stderr: "" });
      await expect(run({})).rejects.toThrow();
    });
  }

  test("exit 2 (argparse error) still throws", async () => {
    const { run } = setup({ code: 2, stdout: "", stderr: "usage: error" });
    await expect(run({})).rejects.toThrow(/usage: error/);
  });

  test("a non-probe action keeps throwing on exit 1 even with a probes-shaped stdout", async () => {
    let toolDef: any;
    const mockPi = {
      registerTool: (def: any) => {
        toolDef = def;
      },
      exec: async () => ({ code: 1, stdout: report([bad]), stderr: "" }),
    } as any;
    adversarialReviewExtension(mockPi);
    const ctx = { cwd: "/x", sessionManager: { getBranch: () => [] } } as any;
    await expect(
      toolDef.execute("c", { action: "detect" }, undefined, undefined, ctx),
    ).rejects.toThrow();
  });
});

describe("adversarialReviewExtension failure output", () => {
  test("a failed run shows stdout then stderr, and keeps the fallbacks", async () => {
    let toolDef: any;
    let result = { code: 0, stdout: "", stderr: "" };
    const mockPi = {
      registerTool: (def: any) => {
        toolDef = def;
      },
      exec: async () => result,
    } as any;
    adversarialReviewExtension(mockPi);

    const ctx = { cwd: "/x", sessionManager: { getBranch: () => [] } } as any;
    const run = () => toolDef.execute("c", { action: "detect" }, undefined, undefined, ctx);

    const stdout = "detected backends dashboard\n";
    const stderr =
      "[adversarial_review] next: pass --backend codex,agy\n[adversarial_review] reason=no-backend\n";
    result = { code: 1, stdout, stderr };
    await expect(run()).rejects.toThrow(new Error(`${stdout}\n\n${stderr}`));

    result = { code: 2, stdout: "partial stdout", stderr: "" };
    await expect(run()).rejects.toThrow(new Error("partial stdout"));

    result = { code: 2, stdout: "", stderr: "only stderr" };
    await expect(run()).rejects.toThrow(new Error("only stderr"));

    result = { code: 2, stdout: "", stderr: "" };
    await expect(run()).rejects.toThrow(new Error("adversarial_review.py exited 2"));

    result = { code: 0, stdout: "ok", stderr: "warning" };
    const success = await run();
    expect(success.content[0].text).toBe("ok\n\nwarning");
  });
});
