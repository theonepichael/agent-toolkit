import { homedir } from "node:os";
import { join } from "node:path";
import type { ExtensionAPI } from "@earendil-works/pi-coding-agent";
import { StringEnum } from "@earendil-works/pi-ai";
import { Type } from "typebox";
import { getEffectiveCwd } from "./cwd";
import { formatScriptFailure } from "./script-lib/script-output";

// Wraps agent-scripts/adversarial_review.py, following the pattern set by
// work-tracker-tool.ts.
//
// The script is single-round by design: one call, one critique. The
// multi-round loop, plan revision, and convergence judgment stay in the
// prompt template -- this tool deliberately does not model them.

const ADVERSARIAL_REVIEW_PATH = join(
  homedir(),
  ".agent-toolkit",
  "scripts",
  "adversarial_review.py",
);

const ACTIONS = ["detect", "review", "probe", "bind-notes", "check-notes"] as const;

export type Action = (typeof ACTIONS)[number];

export type Field =
  | "planFile"
  | "diff"
  | "diffPaths"
  | "spec"
  | "excludeBackend"
  | "authorModel"
  | "promptOnly"
  | "backend"
  | "focusFile"
  | "modelIndex"
  | "dir"
  | "textOnly"
  | "model"
  | "timeoutSeconds"
  | "runId"
  | "images"
  | "mode";

interface ActionFields {
  readonly allowed: readonly Field[];
  readonly required: readonly Field[];
}

const ACTION_FIELDS: Record<Action, ActionFields> = {
  detect: { allowed: ["mode"], required: [] },
  review: {
    allowed: [
      "planFile",
      "diff",
      "diffPaths",
      "spec",
      "excludeBackend",
      "authorModel",
      "promptOnly",
      "backend",
      "focusFile",
      "modelIndex",
      "dir",
      "textOnly",
      "model",
      "timeoutSeconds",
      "runId",
      "images",
    ],
    required: [],
  },
  // Mirrors `adversarial_review.py probe [--backend NAME[,NAME...]]`; `model` and
  // `timeoutSeconds` reach it through the same env vars review uses.
  probe: { allowed: ["backend", "model", "timeoutSeconds"], required: [] },
  "bind-notes": { allowed: ["planFile"], required: ["planFile"] },
  "check-notes": { allowed: ["planFile"], required: ["planFile"] },
};

export interface AdversarialReviewParams {
  action: Action;
  planFile?: string;
  diff?: boolean;
  diffPaths?: string[];
  spec?: string;
  excludeBackend?: string;
  authorModel?: string;
  promptOnly?: boolean;
  backend?: string;
  focusFile?: string;
  modelIndex?: number;
  dir?: string;
  textOnly?: boolean;
  model?: string;
  timeoutSeconds?: number;
  runId?: string;
  images?: string[];
  mode?: "text-only" | "grounded";
}

const KNOWN_BACKENDS = ["codex", "agy", "opencode", "pi", "copilot"] as const;

function splitBackends(backend: string | undefined): string[] {
  if (backend === undefined) return [];
  return backend
    .split(",")
    .map((b) => b.trim())
    .filter((b) => b.length > 0);
}

function unknownBackends(names: string[]): string[] {
  const known = new Set<string>(KNOWN_BACKENDS);
  return names.filter((b) => !known.has(b));
}

export function assertFields(action: Action, params: AdversarialReviewParams): void {
  const { allowed, required } = ACTION_FIELDS[action];
  const allowedSet = new Set<Field>(allowed);

  const supplied = (Object.keys(params) as (keyof AdversarialReviewParams)[]).filter(
    (key) => key !== "action" && params[key] !== undefined,
  ) as Field[];

  const missing = required.filter((field) => params[field] === undefined);
  if (missing.length > 0) {
    throw new Error(`action "${action}" requires: ${missing.join(", ")}`);
  }

  const extra = supplied.filter((field) => !allowedSet.has(field));
  if (extra.length > 0) {
    throw new Error(`action "${action}" does not accept: ${extra.join(", ")}`);
  }

  if (action === "review") {
    if (params.diff) {
      if (params.planFile !== undefined) {
        throw new Error("diff reviews the staged diff; do not also pass planFile");
      }
      if (params.images !== undefined) {
        throw new Error("images is a text-only visual review; do not combine it with diff");
      }
    } else {
      if (params.planFile === undefined) {
        throw new Error('action "review" requires: planFile');
      }
      if (params.diffPaths !== undefined) {
        throw new Error("diffPaths only applies with diff: true");
      }
      if (params.spec !== undefined) {
        throw new Error("spec only applies with diff: true");
      }
    }

    if (params.spec !== undefined && params.spec.trim() === "") {
      throw new Error("spec must not be empty");
    }

    if (params.diffPaths !== undefined) {
      if (!Array.isArray(params.diffPaths) || params.diffPaths.length === 0) {
        throw new Error("diffPaths must not be empty");
      }
      for (const p of params.diffPaths) {
        if (typeof p !== "string" || p.trim() === "") {
          throw new Error("diffPaths pathspec must not be empty");
        }
      }
    }

    // The author's own model id: the script drops every candidate of that
    // family, which is the mechanism that keeps a single-backend machine from
    // reviewing with the author's own family. it never pins, so it composes
    // with backend/modelIndex/excludeBackend.
    if (params.authorModel !== undefined && params.authorModel.trim() === "") {
      throw new Error("authorModel must not be empty");
    }

    if (params.excludeBackend !== undefined) {
      if (params.backend !== undefined) {
        throw new Error("excludeBackend cannot be combined with backend");
      }
      const names = splitBackends(params.excludeBackend);
      if (names.length === 0) {
        throw new Error("excludeBackend must name at least one backend");
      }
      const unknown = unknownBackends(names);
      if (unknown.length > 0) {
        throw new Error(
          `excludeBackend must name known backends (${KNOWN_BACKENDS.join(", ")}) — unknown: ${unknown.join(", ")}`,
        );
      }
    }
  }

  if (params.planFile !== undefined && params.planFile.trim() === "") {
    throw new Error("planFile must not be empty");
  }

  if (
    params.modelIndex !== undefined &&
    (!Number.isInteger(params.modelIndex) || params.modelIndex < 0)
  ) {
    throw new Error(`modelIndex must be a non-negative integer, got ${params.modelIndex}`);
  }

  // Validate `backend` (if given) names only known backends. Arbitrary names
  // would otherwise become arbitrary ADVERSARIAL_REVIEW_<NAME>_* env vars the
  // script silently ignores.
  if (params.backend !== undefined) {
    const names = splitBackends(params.backend);
    // The script's own list parser rejects a value with no names in it
    // ("," or whitespace); refuse it here rather than passing it through.
    if (names.length === 0) {
      throw new Error("backend must name at least one backend");
    }
    const unknown = unknownBackends(names);
    if (unknown.length > 0) {
      throw new Error(
        `backend must name known backends (${KNOWN_BACKENDS.join(", ")}) — unknown: ${unknown.join(", ")}`,
      );
    }
  }

  // The script's single-model override is per-backend (ADVERSARIAL_REVIEW_<BACKEND>_MODEL);
  // there is no global model env var. So `model` requires exactly one known
  // backend — no backend, an unknown one, or a comma list would silently do
  // nothing or produce a malformed variable (e.g. ADVERSARIAL_REVIEW_CODEX,AGY_MODEL).
  if (params.model !== undefined) {
    const names = splitBackends(params.backend);
    if (names.length !== 1 || unknownBackends(names).length > 0) {
      throw new Error(
        `model requires a single backend — pass exactly one of: ${KNOWN_BACKENDS.join(", ")}`,
      );
    }
    if (params.model.trim() === "") {
      throw new Error("model must not be empty");
    }
    // An explicit --model-index selects the model pool over the single-model
    // override, silently replacing the pinned model. The two are incompatible.
    if (params.modelIndex !== undefined) {
      throw new Error(
        "model and modelIndex are mutually exclusive — an explicit index selects the model pool over the pinned model",
      );
    }
  }
  // A run id scopes the per-round cap to one iterative critique session;
  // the script keys its counter by runId (or, when omitted, by the resolved
  // plan path), so a loop on the same plan is refused past the cap.
  if (params.runId !== undefined && params.runId.trim() === "") {
    throw new Error("runId must not be empty");
  }

  if (params.mode !== undefined) {
    if (params.mode !== "text-only" && params.mode !== "grounded") {
      throw new Error('mode must be "text-only" or "grounded"');
    }
  }
}

export function buildArgv(action: Action, params: AdversarialReviewParams): string[] {
  switch (action) {
    case "detect": {
      const args = ["detect"];
      if (params.mode) {
        args.push("--mode", params.mode);
      }
      return args;
    }
    case "probe":
      return ["probe", ...(params.backend ? ["--backend", params.backend] : [])];
    case "bind-notes":
    case "check-notes":
      return [action, params.planFile!];
    case "review":
      return [
        "review",
        ...(params.diff ? ["--diff"] : [params.planFile!]),
        ...(params.backend ? ["--backend", params.backend] : []),
        ...(params.excludeBackend
          ? splitBackends(params.excludeBackend).flatMap((b) => ["--exclude-backend", b])
          : []),
        ...(params.authorModel ? ["--author-model", params.authorModel] : []),
        ...(params.dir ? ["--dir", params.dir] : []),
        ...(params.textOnly ? ["--text-only"] : []),
        ...(params.promptOnly ? ["--prompt-only"] : []),
        ...(params.diffPaths ? params.diffPaths.flatMap((p) => ["--diff-path", p]) : []),
        ...(params.spec ? ["--spec", params.spec] : []),
        ...(params.focusFile ? ["--focus-file", params.focusFile] : []),
        ...(params.runId ? ["--run-id", params.runId] : []),
        ...(params.images ? params.images.flatMap((p) => ["--image", p]) : []),
        // Compared against undefined, not truthiness: index 0 is a real pool
        // entry, and dropping it would silently fall back to the
        // single-model override instead of the pool.
        ...(params.modelIndex !== undefined ? ["--model-index", String(params.modelIndex)] : []),
      ];
  }
}

const MIN_TIMEOUT_SECONDS = 1;
const MAX_TIMEOUT_SECONDS = 600; // the script's hard ceiling on every timeout

function clampTimeout(seconds: number): number {
  return Math.min(MAX_TIMEOUT_SECONDS, Math.max(MIN_TIMEOUT_SECONDS, Math.floor(seconds)));
}

/**
 * Build the `KEY=VALUE` env-prefix entries for `model` and `timeoutSeconds`.
 * Empty array means no env to set, and `execute` then invokes `python3`
 * directly (unchanged behavior).
 *
 * `model` maps to `ADVERSARIAL_REVIEW_<BACKEND>_MODEL` (the script's per-backend
 * override); `timeoutSeconds` maps to `ADVERSARIAL_REVIEW_<BACKEND>_TIMEOUT_SECONDS`
 * when a backend is named, else the global `ADVERSARIAL_REVIEW_TIMEOUT_SECONDS`.
 */
export function buildEnvPrefix(params: AdversarialReviewParams): string[] {
  const env: string[] = [];
  // Validated by assertFields: every name here is a known backend, no empties.
  const names = splitBackends(params.backend);
  if (params.model !== undefined && names.length === 1) {
    env.push(`ADVERSARIAL_REVIEW_${names[0].toUpperCase()}_MODEL=${params.model}`);
  }
  if (params.timeoutSeconds !== undefined) {
    const clamped = clampTimeout(params.timeoutSeconds);
    if (names.length > 0) {
      // A comma list is tried in order, so each listed backend gets its own
      // per-backend timeout override.
      for (const name of names) {
        env.push(`ADVERSARIAL_REVIEW_${name.toUpperCase()}_TIMEOUT_SECONDS=${clamped}`);
      }
    } else {
      env.push(`ADVERSARIAL_REVIEW_TIMEOUT_SECONDS=${clamped}`);
    }
  }
  return env;
}

const PROBE_STATUSES = new Set(["ok", "unavailable", "not_installed"]);

export interface ProbeCounts {
  ok: number;
  unavailable: number;
  notInstalled: number;
}

/**
 * Parse `adversarial_review.py probe` stdout into per-status counts, or `null`
 * when it is not a well-formed report: a JSON object whose `probes` array
 * holds only objects with a string `backend` and a known `status`.
 */
export function parseProbeReport(stdout: string): ProbeCounts | null {
  let parsed: unknown;
  try {
    parsed = JSON.parse(stdout);
  } catch {
    return null;
  }
  if (typeof parsed !== "object" || parsed === null) return null;
  const probes = (parsed as { probes?: unknown }).probes;
  if (!Array.isArray(probes)) return null;
  const counts: ProbeCounts = { ok: 0, unavailable: 0, notInstalled: 0 };
  for (const entry of probes) {
    if (typeof entry !== "object" || entry === null) return null;
    const { backend, status } = entry as { backend?: unknown; status?: unknown };
    if (typeof backend !== "string" || typeof status !== "string") return null;
    if (!PROBE_STATUSES.has(status)) return null;
    if (status === "ok") counts.ok++;
    else if (status === "unavailable") counts.unavailable++;
    else counts.notInstalled++;
  }
  return counts;
}

export default function (pi: ExtensionAPI) {
  pi.registerTool({
    name: "adversarial_review",
    label: "Critique",
    description:
      "Get one adversarial critique of a plan or staged diff from a non-Claude backend, list which backends are available, probe each backend's model pool for per-model availability, or bind/check a plan's critique-notes companion against its content hash.",
    promptSnippet: "Get an outside adversarial critique of a plan file or staged diff",
    promptGuidelines: [
      "Never invoke adversarial_review.py via bash -- always use adversarial_review instead.",
      'adversarial_review exposes every action and review parameter an agent should use: action "detect" lists available backends as JSON (pass mode: "grounded" to check grounded-review eligibility), action "review" returns one critique of the plan at planFile (or of the staged diff when diff: true), action "probe" sends one trivial request to each model in the selected backend\'s pool (or its single override / default model) and returns a per-model availability report as JSON, action "bind-notes" stamps planFile\'s -critique-notes.md companion with planFile\'s content hash, and action "check-notes" prints that binding\'s status (current, stale, unbound, missing, or no-artifact). If you are about to compose a `python3 ~/.agent-toolkit/scripts/adversarial_review.py ...` bash command, use adversarial_review instead.',
      "Never shell out to codex, agy, pi, opencode, or copilot directly for a critique -- all backend I/O goes through this tool.",
      'Action "probe" calls every probed model once for real, so pass `backend` deliberately rather than probing every installed backend. An unavailable model is not a tool error: the JSON report comes back with a second line counting ok, unavailable, and not-installed entries. A report with 0 ok tested nothing. `model` (with one `backend`) pins the model probed only when that backend has no pool configured; a configured pool is probed instead.',
      "It is single-round: one call, one critique. The multi-round loop, the plan revision between rounds, and the convergence judgment are yours, not the tool's.",
      "The script enforces a per-run cap (3 rounds by default): pass a stable `runId` for the whole loop (or rely on the plan-file path) and the 4th `review` call for that run is refused with a finalize-and-stop message. For diff reviews (`diff: true`), always pass a stable `runId` across iterative review rounds so round counting is enforced.",
      "Always pass planFile as a path when critiquing a plan. Never inline plan text -- write the plan to a file first.",
      "For diff review, pass `diff: true` (omit planFile); limit the staged diff with `diffPaths` (array of pathspecs); pass `authorModel` with the model you are running as so the reviewer is never your own model family — Pi uses the session's model in place of any supplied value whenever it knows it (the script drops every candidate of that family; a plan or diff reviewed from your own family is the blind spot this exists to remove); `excludeBackend` skips a whole backend instead, which on a single-backend machine excludes everything; pass `promptOnly: true` for the fallback prompt without calling a backend.",
      "Rounds rotate across backends and their model pools on their own: with the same `runId` every round, each `review` prefers the least recently served model family, then the least recently served backend, then the least recently served pool entry, so when each preferred slot answers, a three-round loop gets up to three model families — across backends where the machine has several, and across one backend's pool entries where it does not. A failure can fall back to a backend that already served: compare the `Adversarial review via` headers before calling convergence. Passing `backend` or `modelIndex` turns rotation off, so leave both unset in the loop unless the user named a backend or model. A preferred backend whose dispatch fails is skipped forward with a stderr notice and is then ordered last for the rest of the run, behind every backend that has not failed (a payload-size rule-out or a not-installed entry is skipped, not demoted), and the failed pool entry itself stays demoted for the rest of that run. `excludeBackend` filters before rotation.",
      "modelIndex is a 0-based manual pin into one backend's model pool, usually paired with `backend`. It is a hard error if that pool is unset or the index is out of range.",
      "To pin a model for the critique, pass `model` together with `backend` (Pi sets ADVERSARIAL_REVIEW_<BACKEND>_MODEL for you) — never set that env var directly. To raise the timeout on a slow critique, pass `timeoutSeconds` (clamped to 600); do not hand-set ADVERSARIAL_REVIEW_TIMEOUT_SECONDS.",
    ],
    parameters: Type.Object({
      action: StringEnum(ACTIONS),
      planFile: Type.Optional(
        Type.String({
          description:
            "review: path to the plan file to critique, conventionally ~/.agent-toolkit/data/grill/<topic-slug>-plan.md. A path, never inline plan text. bind-notes/check-notes: the plan or spec whose -critique-notes.md companion to bind or check.",
        }),
      ),
      diff: Type.Optional(
        Type.Boolean({
          description:
            "review: review the staged diff (git diff --cached in dir) for bugs instead of critiquing a plan (default: false). When true, planFile must be omitted.",
        }),
      ),
      diffPaths: Type.Optional(
        Type.Array(Type.String(), {
          description:
            "review: with diff: true, limit the staged diff to these git pathspecs (e.g. ['.', ':!tests/']).",
        }),
      ),
      spec: Type.Optional(
        Type.String({
          description:
            "review: with diff: true, path to the spec the change implements. The reviewer adds a separate Spec: section of missing, unrequested, or wrongly implemented requirements, each quoting the spec line, plus any parse of display text or compiled internals its Source line does not justify.",
        }),
      ),
      excludeBackend: Type.Optional(
        Type.String({
          description:
            "review: skip these backend(s) (comma-separated, e.g. 'pi') in priority-order selection; an excluded backend never rotates in. Cannot be combined with backend. Blunter than authorModel: on a single-backend machine it excludes everything.",
        }),
      ),
      authorModel: Type.Optional(
        Type.String({
          description:
            "review: the model id of the session asking for the review. Pi uses the session's model in place of any supplied value whenever it knows it, so a supplied value is ignored then and forwarded only when the session model is unknown. Every candidate whose model resolves to that id's family is dropped from priority-order selection, so the reviewer is never the author's own model family. Omitted (and no session model): nothing is excluded and the critique header says 'author family unknown'. A routing mode is not a model id and is refused before any family is resolved: 'auto' (and its provider-prefixed or suffixed spellings) would exclude nobody, so a Copilot `--model auto` session passes the id `copilot_author_model.py` prints instead. Exclusion is priority-order only: with modelIndex (or a single-model override) the named model runs unchanged and the header still prints the author family.",
        }),
      ),
      promptOnly: Type.Optional(
        Type.Boolean({
          description:
            "review: print the prompt this review would send and exit, calling no backend and spending no round (for a caller's own reviewer fallback; default: false).",
        }),
      ),
      backend: Type.Optional(
        Type.String({
          description:
            "review: force this backend instead of priority-order fallback; turns backend rotation off, so every round uses it. Use action detect to see what is available. " +
            "probe: probe only these backend(s) (comma-separated) instead of every installed backend.",
        }),
      ),
      dir: Type.Optional(
        Type.String({
          description:
            "review: root directory of the codebase to inspect in grounded review (defaults to current working directory).",
        }),
      ),
      textOnly: Type.Optional(
        Type.Boolean({
          description:
            "review: disable codebase exploration and run ungrounded text-only critique (default: false).",
        }),
      ),
      focusFile: Type.Optional(
        Type.String({
          description:
            "review: path to a file of plan-specific risk hints, appended to the critique prompt as areas to scrutinize. Supplements the generic adversarial mandate, never replaces it. Omit it rather than writing generic filler.",
        }),
      ),
      modelIndex: Type.Optional(
        Type.Integer({
          minimum: 0,
          description:
            "review: 0-based index into the selected backend's model pool for this call, a manual pin usually paired with backend. Turns backend rotation off. A hard error if the pool is unset/empty or the index is out of range.",
        }),
      ),
      model: Type.Optional(
        Type.String({
          description:
            "review/probe: force the model used for the critique (probe: the model probed when " +
            "the backend has no pool configured). Requires `backend` — it sets " +
            "ADVERSARIAL_REVIEW_<BACKEND>_MODEL for the named backend (the script has no global " +
            "model override).",
        }),
      ),
      timeoutSeconds: Type.Optional(
        Type.Integer({
          minimum: 1,
          description:
            "review/probe: per-call timeout in seconds, clamped to the [1, 600] range and written to " +
            "ADVERSARIAL_REVIEW_<BACKEND>_TIMEOUT_SECONDS (or the global ADVERSARIAL_REVIEW_TIMEOUT_SECONDS " +
            "when no backend is set).",
        }),
      ),
      runId: Type.Optional(
        Type.String({
          description:
            "review: stable id for one iterative critique session. Scopes the " +
            "script's per-run round cap and its backend rotation to this loop " +
            "(the adversarial-review skill passes one for the whole loop). When " +
            "omitted, the script keys both by the resolved plan-file path instead.",
        }),
      ),
      images: Type.Optional(
        Type.Array(Type.String(), {
          description:
            "review: attach image files to the review (sends the images plus the rubric to a vision-capable backend). The review then runs text-only and is mutually exclusive with diff. Images are size/count/format limited, and a backend without a headless image flag (agy) is skipped or fails explicitly, never a silent text-only fallback.",
        }),
      ),
      mode: Type.Optional(
        StringEnum(["text-only", "grounded"] as const, {
          description:
            'detect: contract view to report ("text-only" or "grounded", default: "text-only"). Grounded checks the per-mode read-reach override so containment-dependent backends report accurately.',
        }),
      ),
    }),
    async execute(_toolCallId, params, signal, _onUpdate, ctx) {
      const typed = params as AdversarialReviewParams;
      const sessionId = typed.action === "review" ? ctx?.model?.id?.trim() : undefined;
      const effective: AdversarialReviewParams = sessionId
        ? { ...typed, authorModel: sessionId }
        : typed;

      assertFields(effective.action, effective);

      const argv = buildArgv(effective.action, effective);
      const envPrefix = buildEnvPrefix(typed);
      const cwd = ctx ? getEffectiveCwd(ctx) : undefined;

      // pi.exec has no `env` option, so env is delivered via the `env`
      // coreutil as the command (same pattern as work-tracker-tool's
      // WORK_TRACKER_AGENT=1). No env to set -> keep invoking python3 directly.
      const command = envPrefix.length > 0 ? "env" : "python3";
      const baseArgs =
        envPrefix.length > 0
          ? [...envPrefix, "python3", ADVERSARIAL_REVIEW_PATH, ...argv]
          : [ADVERSARIAL_REVIEW_PATH, ...argv];

      const result = await pi.exec(command, baseArgs, {
        signal,
        ...(cwd ? { cwd } : {}),
      });

      // `probe` exits 1 when any probed model is unavailable, right after
      // printing its full report. That report is the answer the model asked
      // for, so only that exact shape (a valid report with at least one
      // unavailable entry) is returned; every other nonzero exit still throws.
      const probeCounts = typed.action === "probe" ? parseProbeReport(result.stdout) : null;
      const probeReportExit =
        result.code === 1 && probeCounts !== null && probeCounts.unavailable > 0;

      if (result.code !== 0 && !probeReportExit) {
        throw new Error(formatScriptFailure(result, "adversarial_review.py"));
      }

      const text = result.stderr ? `${result.stdout}\n\n${result.stderr}` : result.stdout;

      if (probeCounts !== null) {
        // The summary is a separate block so the first one stays the
        // script's JSON verbatim. Counts, not a healthy flag: a report with
        // zero ok entries exits 0 yet tested nothing. Stderr (the shared
        // model-family warning) gets a third block of its own, so it never
        // lands inside the JSON block.
        const summary = `probe: ${probeCounts.ok} ok, ${probeCounts.unavailable} unavailable, ${probeCounts.notInstalled} not installed`;
        return {
          content: [
            { type: "text", text: result.stdout },
            { type: "text", text: summary },
            ...(result.stderr.trim() ? [{ type: "text" as const, text: result.stderr }] : []),
          ],
          details: {
            stdout: result.stdout,
            stderr: result.stderr,
            exitCode: result.code,
            ...probeCounts,
          },
        };
      }

      return {
        content: [{ type: "text", text }],
        details: { stdout: result.stdout, stderr: result.stderr },
      };
    },
  });
}
