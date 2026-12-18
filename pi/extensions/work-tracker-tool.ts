import { homedir } from "node:os";
import { join } from "node:path";
import type { ExtensionAPI } from "@earendil-works/pi-coding-agent";
import { StringEnum } from "@earendil-works/pi-ai";
import { Type } from "typebox";
import { getEffectiveCwd } from "./cwd";
import { formatScriptFailure } from "./script-lib/script-output";

// Wraps agent-scripts/work_tracker.py. Numeric slugs are refused on
// mutating actions: two earlier designs both risked silently mutating the
// wrong item when a number drifted between the model's decision and the
// call landing.

const WORK_TRACKER_PATH = join(homedir(), ".agent-toolkit", "scripts", "work_tracker.py");
const GUARD_RAILS_PATH = join(homedir(), ".agent-toolkit", "scripts", "guard_rails.py");

const ACTIONS = [
  "render",
  "list",
  "ready",
  "show",
  "add",
  "update",
  "validate",
  "start",
  "done",
  "obe",
  "reopen",
  "review",
  "approve",
  "reject",
  "sendback",
  "gate_set",
  "gate_pass",
  "acceptance_set",
  "verifier_check",
  "contract_touch",
  "slug_check",
  "cited_by",
  "run",
  "runs",
  "backfill_gate",
  "rename",
  "remove",
  "block",
  "unblock",
  "prune",
  "archive",
  "recap",
  "worktree",
  "machine_id",
  "integration_merge",
  "pending_add",
  "pending_update",
  "pending_list",
  "out_of_scope_add",
  "out_of_scope_link",
  "out_of_scope_unlink",
  "out_of_scope_remove",
  "out_of_scope_list",
  "out_of_scope_show",
] as const;

export type Action = (typeof ACTIONS)[number];

export type Field =
  | "slug"
  | "secondarySlug"
  | "patch"
  | "feedback"
  | "status"
  | "raw"
  | "prefix"
  | "apply"
  | "force"
  | "allowMain"
  | "claimedBy"
  | "refresh"
  | "backend"
  | "reason"
  | "reasonFile"
  | "supersededBy"
  | "command"
  | "paths"
  | "timeout"
  | "cwd"
  | "skipBootstrap"
  | "repo"
  | "branch"
  | "base"
  | "repair"
  | "push"
  | "if_rev"
  | "operator_override"
  | "rotate_token"
  | "verifier_token_file"
  | "acceptance"
  | "commit"
  | "range"
  | "allow"
  | "older_than"
  | "dry_run"
  | "round"
  | "fault";

interface ActionFields {
  readonly allowed: readonly Field[];
  readonly required: readonly Field[];
}

// Exhaustive, matching the spec's Per-action field requirements table.
const ACTION_FIELDS: Record<Action, ActionFields> = {
  render: { allowed: [], required: [] },
  list: { allowed: ["status", "raw"], required: [] },
  ready: { allowed: ["prefix", "repo"], required: [] },
  show: { allowed: ["slug"], required: ["slug"] },
  add: { allowed: ["patch"], required: ["patch"] },
  update: { allowed: ["slug", "patch"], required: ["slug", "patch"] },
  validate: { allowed: [], required: [] },
  start: {
    allowed: ["slug", "force", "allowMain", "claimedBy", "cwd"],
    required: ["slug"],
  },
  done: { allowed: ["slug"], required: ["slug"] },
  obe: {
    allowed: ["slug", "reason", "reasonFile", "supersededBy", "force"],
    required: ["slug"],
  },
  reopen: { allowed: ["slug", "force"], required: ["slug"] },
  review: { allowed: ["slug"], required: ["slug"] },
  approve: { allowed: ["slug"], required: ["slug"] },
  reject: { allowed: ["slug", "feedback"], required: ["slug", "feedback"] },
  sendback: {
    allowed: ["slug", "feedback", "round", "reason", "fault"],
    required: ["slug", "feedback", "round", "reason", "fault"],
  },
  gate_set: { allowed: ["slug", "patch"], required: ["slug", "patch"] },
  gate_pass: {
    allowed: ["slug", "patch", "verifier_token_file"],
    required: ["slug"],
  },
  acceptance_set: {
    allowed: ["slug", "acceptance", "if_rev", "operator_override", "rotate_token"],
    required: ["slug", "acceptance", "if_rev"],
  },
  verifier_check: {
    allowed: ["slug", "verifier_token_file"],
    required: ["slug", "verifier_token_file"],
  },
  contract_touch: { allowed: ["slug", "repo", "commit", "range"], required: ["slug"] },
  slug_check: { allowed: ["slug", "repo", "allow"], required: ["repo"] },
  cited_by: { allowed: ["paths"], required: ["paths"] },
  run: { allowed: ["slug", "command", "timeout", "cwd"], required: ["slug", "command"] },
  runs: { allowed: ["slug"], required: ["slug"] },
  backfill_gate: { allowed: ["apply"], required: [] },
  rename: { allowed: ["slug", "secondarySlug"], required: ["slug", "secondarySlug"] },
  remove: { allowed: ["slug"], required: ["slug"] },
  block: { allowed: ["slug", "secondarySlug"], required: ["slug", "secondarySlug"] },
  unblock: { allowed: ["slug", "secondarySlug"], required: ["slug", "secondarySlug"] },
  prune: { allowed: ["force"], required: ["force"] },
  archive: { allowed: ["older_than", "dry_run"], required: [] },
  recap: { allowed: ["refresh", "backend"], required: [] },
  worktree: {
    allowed: ["slug", "force", "skipBootstrap", "repo", "branch", "base"],
    required: [],
  },
  machine_id: { allowed: ["repair"], required: [] },
  integration_merge: {
    allowed: ["slug", "repo", "branch", "push"],
    required: ["slug"],
  },
  pending_add: { allowed: ["patch"], required: ["patch"] },
  pending_update: { allowed: ["slug", "patch"], required: ["slug", "patch"] },
  pending_list: { allowed: [], required: [] },
  out_of_scope_add: {
    allowed: ["slug", "reasonFile", "secondarySlug"],
    required: ["slug", "reasonFile"],
  },
  out_of_scope_link: {
    allowed: ["slug", "secondarySlug"],
    required: ["slug", "secondarySlug"],
  },
  out_of_scope_unlink: {
    allowed: ["slug", "secondarySlug"],
    required: ["slug", "secondarySlug"],
  },
  out_of_scope_remove: { allowed: ["slug"], required: ["slug"] },
  out_of_scope_list: { allowed: [], required: [] },
  out_of_scope_show: { allowed: ["slug"], required: ["slug"] },
};

// Actions that mutate an existing item by identity -- numeric slugs are
// rejected here (see the spec's Context: a numeric position resolved at
// call time can't be told apart from one that's drifted to a different
// item since the model decided to act). Read-only actions and the two
// "create" actions (add/pending_add, which never take slug at all) are
// deliberately absent.
const MUTATING_ACTIONS: ReadonlySet<Action> = new Set([
  "update",
  "start",
  "done",
  "obe",
  "reopen",
  "review",
  "approve",
  "reject",
  "sendback",
  "gate_set",
  "gate_pass",
  "acceptance_set",
  "run",
  "rename",
  "remove",
  "block",
  "unblock",
  "integration_merge",
  "pending_update",
  "out_of_scope_link",
  "out_of_scope_unlink",
  "out_of_scope_remove",
]);

const NUMERIC_ID = /^\d+$/;

export interface WorkTrackerParams {
  action: Action;
  slug?: string;
  secondarySlug?: string;
  patch?: Record<string, unknown>;
  feedback?: string;
  status?: string;
  raw?: boolean;
  prefix?: string;
  apply?: boolean;
  force?: boolean;
  allowMain?: boolean;
  claimedBy?: string;
  refresh?: boolean;
  backend?: string;
  reason?: string;
  reasonFile?: string;
  supersededBy?: string;
  command?: string[];
  paths?: string[];
  timeout?: number;
  round?: number;
  fault?: "worker" | "brief" | "foreman";
  cwd?: string;
  skipBootstrap?: boolean;
  repo?: string;
  branch?: string;
  base?: string;
  repair?: boolean;
  push?: boolean;
  if_rev?: number;
  operator_override?: boolean;
  rotate_token?: boolean;
  verifier_token_file?: string;
  acceptance?: Record<string, unknown>;
  commit?: string;
  range?: string;
  allow?: Record<string, string>;
  older_than?: string;
  dry_run?: boolean;
}

export function assertNotNumericIdentity(action: Action, params: WorkTrackerParams): void {
  if (!MUTATING_ACTIONS.has(action)) return;
  for (const field of ["slug", "secondarySlug"] as const) {
    const value = params[field];
    if (typeof value === "string" && NUMERIC_ID.test(value)) {
      throw new Error(
        `${field} must be a slug for action "${action}", not a numeric ` +
          `position -- call action: "show" with this position first and ` +
          `use its id field`,
      );
    }
  }
}

export function assertFields(action: Action, params: WorkTrackerParams): void {
  const { allowed, required } = ACTION_FIELDS[action];
  const allowedSet = new Set<Field>(allowed);

  const supplied = (Object.keys(params) as (keyof WorkTrackerParams)[]).filter(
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

  if ((action === "add" || action === "pending_add") && !params.patch?.id) {
    throw new Error(`action "${action}" requires patch.id`);
  }

  if (action === "prune" && params.force !== true) {
    throw new Error('action "prune" requires force: true to run');
  }

  if (action === "worktree" && !params.slug && !params.repo) {
    throw new Error('action "worktree" requires slug or repo');
  }

  if (action === "obe" && (params.reason === undefined) === (params.reasonFile === undefined)) {
    throw new Error('action "obe" requires exactly one of reason, reasonFile');
  }
}

function shellQuote(word: string): string {
  return /^[A-Za-z0-9_./:=@%+-]+$/.test(word) ? word : `'${word.replace(/'/g, "'\\''")}'`;
}

/**
 * Ask the shared guard whether a foreman worker may run this tracker
 * subcommand, and throw unless it allows. Fails closed: a guard that cannot
 * answer refuses in a worker session.
 */
async function assertWorkerMayRun(
  pi: ExtensionAPI,
  argv: string[],
  cwd: string,
  signal: AbortSignal | undefined,
): Promise<void> {
  let reason = "guard-rails could not decide; a worker session fails closed";
  try {
    const result = await pi.exec(
      "python3",
      [
        GUARD_RAILS_PATH,
        "--harness",
        "pi",
        "--tool",
        "bash",
        "--cwd",
        cwd,
        "--command",
        // The whole argv, shell-quoted: `run` carries a child command the
        // policy must judge too.
        ["work_tracker.py", ...argv].map(shellQuote).join(" "),
      ],
      { signal, timeout: 5000 },
    );
    if (result.code === 0) {
      const verdict = JSON.parse(result.stdout) as { decision?: unknown; reason?: unknown };
      if (verdict.decision === "allow" || verdict.decision === "warn") return;
      if (typeof verdict.reason === "string" && verdict.reason) reason = verdict.reason;
    }
  } catch {
    // fall through to the refusal
  }
  throw new Error(reason);
}

export function buildArgv(action: Action, params: WorkTrackerParams): string[] {
  const patchJson = () => JSON.stringify(params.patch);
  switch (action) {
    case "render":
      return ["render"];
    case "ready":
      return [
        "ready",
        ...(params.prefix ? ["--prefix", params.prefix] : []),
        ...(params.repo !== undefined ? ["--repo", params.repo] : []),
      ];
    case "list":
      return [
        "list",
        ...(params.status ? ["--status", params.status] : []),
        ...(params.raw ? ["--raw"] : []),
      ];
    case "show":
      return ["show", params.slug!];
    case "add":
      return ["add", patchJson()];
    case "update":
      return ["update", params.slug!, patchJson()];
    case "validate":
      return ["validate"];
    case "start":
      return [
        "start",
        params.slug!,
        ...(params.force ? ["--force"] : []),
        ...(params.allowMain ? ["--allow-main"] : []),
        ...(params.claimedBy ? ["--claimed-by", params.claimedBy] : []),
      ];
    case "done":
      return ["done", params.slug!];
    case "obe":
      return [
        "obe",
        params.slug!,
        ...(params.reason !== undefined ? ["--reason", params.reason] : []),
        ...(params.reasonFile !== undefined ? ["--reason-file", params.reasonFile] : []),
        ...(params.supersededBy !== undefined ? ["--superseded-by", params.supersededBy] : []),
        ...(params.force ? ["--force"] : []),
      ];
    case "reopen":
      return ["reopen", params.slug!, ...(params.force ? ["--force"] : [])];
    case "review":
      return ["review", params.slug!];
    case "approve":
      return ["approve", params.slug!];
    case "reject":
      return ["reject", params.slug!, params.feedback!];
    case "sendback":
      return [
        "sendback",
        params.slug!,
        "--feedback",
        params.feedback!,
        "--round",
        String(params.round!),
        "--reason",
        params.reason!,
        "--fault",
        params.fault!,
      ];
    case "gate_set":
      return ["gate-set", params.slug!, patchJson()];
    case "gate_pass":
      return [
        "gate-pass",
        params.slug!,
        ...(params.patch ? [patchJson()] : []),
        ...(params.verifier_token_file
          ? ["--verifier-token-file", params.verifier_token_file]
          : []),
      ];
    case "acceptance_set":
      return [
        "acceptance-set",
        params.slug!,
        JSON.stringify(params.acceptance),
        "--if-rev",
        String(params.if_rev),
        ...(params.operator_override ? ["--operator-override"] : []),
        ...(params.rotate_token ? ["--rotate-token"] : []),
      ];
    case "verifier_check":
      return ["verifier-check", params.slug!, "--verifier-token-file", params.verifier_token_file!];
    case "contract_touch":
      return [
        "contract-touch",
        params.slug!,
        ...(params.repo ? ["--repo", params.repo] : []),
        ...(params.commit ? ["--commit", params.commit] : []),
        ...(params.range ? ["--range", params.range] : []),
      ];
    case "slug_check":
      return [
        "slug-check",
        ...(params.slug ? ["--slug", params.slug] : []),
        "--repo",
        params.repo!,
        ...Object.entries(params.allow ?? {}).flatMap(([finding, reason]) => [
          "--allow",
          finding,
          reason,
        ]),
      ];
    case "cited_by":
      return ["cited-by", ...params.paths!];
    case "run":
      return [
        "run",
        params.slug!,
        ...(params.timeout ? ["--timeout", String(params.timeout)] : []),
        ...(params.cwd ? ["--cwd", params.cwd] : []),
        "--",
        ...params.command!,
      ];
    case "runs":
      return ["runs", params.slug!];
    case "backfill_gate":
      return ["backfill-gate", ...(params.apply ? ["--apply"] : [])];
    case "rename":
      return ["rename", params.slug!, params.secondarySlug!];
    case "remove":
      return ["remove", params.slug!];
    case "block":
      return ["block", params.slug!, params.secondarySlug!];
    case "unblock":
      return ["unblock", params.slug!, params.secondarySlug!];
    case "prune":
      return ["prune", "--force"];
    case "archive": {
      const argv = ["archive"];
      if (params.older_than !== undefined) {
        argv.push("--older-than", String(params.older_than));
      }
      if (params.dry_run === true) {
        argv.push("--dry-run");
      }
      return argv;
    }
    case "recap":
      return [
        "recap",
        ...(params.refresh ? ["--refresh"] : []),
        ...(params.backend ? ["--backend", params.backend] : []),
      ];
    case "worktree":
      return [
        "worktree",
        ...(params.slug ? [params.slug] : []),
        ...(params.repo ? ["--repo", params.repo] : []),
        ...(params.branch ? ["--branch", params.branch] : []),
        ...(params.base ? ["--base", params.base] : []),
        ...(params.skipBootstrap ? ["--skip-bootstrap"] : []),
        ...(params.force ? ["--force"] : []),
      ];
    case "machine_id":
      return ["machine-id", ...(params.repair ? ["--repair"] : [])];
    case "integration_merge":
      return [
        "integration-merge",
        params.slug!,
        ...(params.repo ? ["--repo", params.repo] : []),
        ...(params.branch ? ["--branch", params.branch] : []),
        ...(params.push ? ["--push"] : []),
      ];
    case "pending_add":
      return ["pending", "add", patchJson()];
    case "pending_update":
      return ["pending", "update", params.slug!, patchJson()];
    case "pending_list":
      return ["pending", "list"];
    case "out_of_scope_add":
      return [
        "out-of-scope",
        "add",
        params.slug!,
        "--reason-file",
        params.reasonFile!,
        ...(params.secondarySlug ? ["--related-item", params.secondarySlug] : []),
      ];
    case "out_of_scope_link":
      return ["out-of-scope", "link", params.slug!, params.secondarySlug!];
    case "out_of_scope_unlink":
      return ["out-of-scope", "unlink", params.slug!, params.secondarySlug!];
    case "out_of_scope_remove":
      return ["out-of-scope", "remove", params.slug!];
    case "out_of_scope_list":
      return ["out-of-scope", "list"];
    case "out_of_scope_show":
      return ["out-of-scope", "show", params.slug!];
  }
}

export default function (pi: ExtensionAPI) {
  pi.registerTool({
    name: "work_tracker",
    label: "Backlog",
    description: "Read and mutate the personal work_tracker.py backlog/pending store.",
    promptSnippet: "Read or mutate the personal backlog/pending store",
    promptGuidelines: [
      "Never invoke work_tracker.py via bash, for any reason, including a plain read like listing pending items or checking status -- always use work_tracker instead. This applies to every action, not just ones a slash command already told you to use work_tracker for.",
      "work_tracker covers everything work_tracker.py's CLI does: render, list, ready, show, add, update, validate, start, done, obe, reopen, review, approve, reject, sendback, gate_set, gate_pass, acceptance_set, verifier_check, contract_touch, slug_check, cited_by, run, runs, backfill_gate, rename, remove, block, unblock, prune, archive, recap, worktree, machine_id, integration_merge, pending_add, pending_update, pending_list, and the out_of_scope_* actions. If you're about to compose a `python3 ~/.agent-toolkit/scripts/work_tracker.py ...` bash command for any of these, use work_tracker with the matching action instead.",
      "verifier tokens are private: acceptance_set prints a token-file path (never the token); pass that path via verifier_token_file to gate_pass/verifier_check, never the file's contents. Keep the path out of item notes, feedback, and worker prompts.",
      "work_tracker's patch field is a plain object, not a JSON string -- never hand-encode it.",
      'work_tracker refuses a numeric slug on any mutating action -- call action: "show" first to resolve a numeric position to its real slug.',
      "start refuses to run from a main/master checkout (worktree guard) or when the item is actively claimed by another live session (claim collision) -- pass cwd to evaluate the guard and stamp the claim from a dedicated worktree, allowMain to bypass the guard, force to take over a live claim, or claimedBy to correct a wrong auto-detected harness name.",
      "Lifecycle status moves go through the dedicated actions (start/review/approve/reject/done/obe/reopen) -- the update action's patch refuses status, claimed_by, and obe; reopen (in-progress, done, or obe -> open) releases the claim and invalidates a passed gate, force to release a foreign live claim.",
      "obe closes an open item as overtaken by events: its need went away without this item doing the work (pass supersededBy when something else delivered it). It is not done (nothing shipped), not out_of_scope_add (a need deliberately declined), and not remove (an item that should never have existed). Propose it with concrete evidence and run it only after the user confirms that item; never use it to close an item whose work stalled or whose gate failed. It refuses while other open items still depend on the item -- OBE or unblock those first.",
      "machine_id prints this machine's id; with repair: true it creates a missing id file or backs up and replaces an invalid one (never a valid or unreadable one). Use it when start or another mutation fails naming the machine id file.",
      "worktree creates or reuses a git worktree and bootstraps project dependencies for a backlog item (by slug) or repository (by repo). Never create worktrees manually with git worktree add or bare bootstrap scripts.",
    ],
    parameters: Type.Object({
      action: StringEnum(ACTIONS),
      slug: Type.Optional(
        Type.String({
          description:
            "Primary identifier: backlog item slug or number, or out-of-scope concept slug.",
        }),
      ),
      secondarySlug: Type.Optional(
        Type.String({
          description:
            "Secondary identifier: new slug (rename), blocker slug (block/unblock), backlog slug (out_of_scope_link/unlink), or related item (out_of_scope_add).",
        }),
      ),
      patch: Type.Optional(
        Type.Record(Type.String(), Type.Unknown(), {
          description:
            "JSON patch body for update/gate_set/pending_update, or the new-item body for add/pending_add " +
            "(id goes inside patch, e.g. patch.id -- never also pass slug for those two actions). Common keys: " +
            "summary, context, next_steps, priority, category, related_files (array of {path, note}), " +
            "blocked_by (array of slugs, add only); update refuses status/claimed_by/gate/blocked_by -- " +
            "lifecycle moves use the start/review/approve/reject/done/obe/reopen actions. gate_set " +
            "wants {required: boolean, criteria: string[]}; gate_pass " +
            'wants {coverage: {"<criterion#>": "run:<run_id>" or "manual:<note>"}}; pending_add ' +
            "wants {id, description, kind, source_ref?, context?, next_steps?, sent_at?, due?}; " +
            "sent_at (when the ask went out) and due (date to act by) are YYYY-MM-DD, " +
            "and pending_update accepts both, with null clearing either.",
        }),
      ),
      feedback: Type.Optional(
        Type.String({
          description:
            "reject: rejection feedback text. sendback: path to the feedback file " +
            "(its text is stored in the journal event).",
        }),
      ),
      status: Type.Optional(Type.String({ description: "list: filter by status." })),
      raw: Type.Optional(Type.Boolean({ description: "list: machine-readable TSV output." })),
      prefix: Type.Optional(
        Type.String({
          description:
            'ready: only items whose slug starts with this, e.g. "fix-". A naming filter only.',
        }),
      ),
      apply: Type.Optional(
        Type.Boolean({ description: "backfill_gate: write changes instead of a dry run." }),
      ),
      force: Type.Optional(
        Type.Boolean({
          description:
            "prune: must be true -- confirms the destructive prune. start: take over " +
            "an item actively claimed by another live session. reopen/obe: release a claim " +
            "another live session holds. worktree: pass --force to git worktree add.",
        }),
      ),
      allowMain: Type.Optional(
        Type.Boolean({
          description:
            "start: allow starting from a main/master checkout, bypassing the worktree guard.",
        }),
      ),
      claimedBy: Type.Optional(
        Type.String({
          description: "start: override the auto-detected claiming harness name.",
        }),
      ),
      skipBootstrap: Type.Optional(
        Type.Boolean({ description: "worktree: skip dependency bootstrapping." }),
      ),
      repair: Type.Optional(
        Type.Boolean({
          description:
            "machine_id: create a missing id file, or back up and replace an invalid one.",
        }),
      ),
      older_than: Type.Optional(
        Type.String({
          description:
            "archive: close-date age threshold for closed (done/obe) items, whole days as N or Nd, at least 1 (default: 14d).",
        }),
      ),
      dry_run: Type.Optional(
        Type.Boolean({
          description: "archive: preview items to archive without moving them.",
        }),
      ),
      repo: Type.Optional(
        Type.String({
          description:
            "slug_check/worktree/integration_merge: path to git repository (when not " +
            "resolving from backlog item). slug_check normalizes it to the worktree root. " +
            "ready: a repository name or path; names match directory names, paths resolve " +
            "to the main checkout, and a blank or unresolved path is refused.",
        }),
      ),
      branch: Type.Optional(
        Type.String({
          description:
            "worktree: explicit branch name for worktree. integration_merge: source branch to merge (default: item slug).",
        }),
      ),
      base: Type.Optional(
        Type.String({
          description:
            "worktree: start point for a newly created branch (default: the item's integration_branch, else HEAD).",
        }),
      ),
      push: Type.Optional(
        Type.Boolean({
          description: "integration_merge: push to remote after merging.",
        }),
      ),
      if_rev: Type.Optional(
        Type.Number({
          description:
            "acceptance_set: the store rev from show/render, required even for slugs " +
            "(get it from '# rev=N' immediately before the call).",
        }),
      ),
      operator_override: Type.Optional(
        Type.Boolean({
          description:
            "acceptance_set: lift the freeze on a worked item (operator only; records " +
            "an override history entry and invalidates the gate).",
        }),
      ),
      rotate_token: Type.Optional(
        Type.Boolean({
          description:
            "acceptance_set: regenerate the verifier token for unchanged acceptance " +
            "(recovers a lost token file).",
        }),
      ),
      verifier_token_file: Type.Optional(
        Type.String({
          description:
            "gate_pass/verifier_check: path to the verifier token file. Always a path, " +
            "never the token value -- keep the path private.",
        }),
      ),
      acceptance: Type.Optional(
        Type.Record(Type.String(), Type.Unknown(), {
          description:
            "acceptance_set: the acceptance object {criteria: [{text, refs: [{repo, path, " +
            "clause}]}], independent_verifier: bool}.",
        }),
      ),
      commit: Type.Optional(
        Type.String({
          description: "contract_touch: inspect one commit's diff instead of the staged diff.",
        }),
      ),
      range: Type.Optional(
        Type.String({
          description:
            "contract_touch: inspect every commit on the branch (e.g. 'main..HEAD') " +
            "instead of the staged diff.",
        }),
      ),
      allow: Type.Optional(
        Type.Record(Type.String(), Type.String(), {
          description:
            "slug_check: map of <path>:<line>:<id> findings to their recorded " +
            "override reasons -- per finding, never a blanket bypass.",
        }),
      ),
      refresh: Type.Optional(Type.Boolean({ description: "recap: bypass the freshness cache." })),
      backend: Type.Optional(Type.String({ description: "recap: force this backend." })),
      reason: Type.Optional(
        Type.String({
          description:
            "obe: why the item's need went away. sendback: what was wrong, one of " +
            "over-built, weak-tests, reuse-existing, wrong-behavior, design, " +
            "report-rules, docs-sync, other.",
        }),
      ),
      fault: Type.Optional(
        StringEnum(["worker", "brief", "foreman"] as const, {
          description:
            "sendback: whose miss it was -- the worker, a changed brief, or the foreman.",
        }),
      ),
      supersededBy: Type.Optional(
        Type.String({
          description:
            "obe: what delivered the need instead -- an item slug, commit, PR URL, or release.",
        }),
      ),
      reasonFile: Type.Optional(
        Type.String({
          description:
            "out_of_scope_add: path to a file with the rejection reason. obe: path to a file " +
            "with the reason (alternative to reason).",
        }),
      ),
      command: Type.Optional(
        Type.Array(Type.String(), {
          description:
            "run: argv to execute and record as evidence -- pre-tokenized, executed " +
            'without a shell (e.g. ["pytest", "-q"]).',
        }),
      ),
      paths: Type.Optional(
        Type.Array(Type.String(), {
          description:
            "cited_by: candidate path(s) to check for citations in related_files " +
            "(files or directories; exit 0 no citation by an open item -- done and obe " +
            "items are closed --, 1 at least one, 2 store unreadable, " +
            "75 migration-lock refusal; 2 and 75 surface as errors).",
        }),
      ),
      timeout: Type.Optional(
        Type.Number({
          description: "run: kill the command after this many seconds (default 1800).",
        }),
      ),
      round: Type.Optional(
        Type.Integer({
          minimum: 1,
          description: "sendback: the send-back round number (an integer >= 1).",
        }),
      ),
      cwd: Type.Optional(
        Type.String({
          description:
            "run: working directory for command execution (defaults to repo root of item's related_files, or session cwd). start: working directory for worktree-guard evaluation and claim stamping.",
        }),
      ),
    }),
    async execute(_toolCallId, params, signal, _onUpdate, ctx) {
      const typed = params as WorkTrackerParams;

      assertNotNumericIdentity(typed.action, typed);
      assertFields(typed.action, typed);

      const argv = buildArgv(typed.action, typed);
      const cwd =
        typed.action === "start" && typed.cwd ? typed.cwd : ctx ? getEffectiveCwd(ctx) : undefined;

      // A foreman worker's tracker calls get the same worker policy as its
      // Bash calls (agent-scripts/worker_policy.py): this tool runs the CLI
      // through pi.exec, which no tool_call guard sees.
      if ((process.env.AGENT_TOOLKIT_WORKER ?? "").trim() !== "") {
        await assertWorkerMayRun(pi, argv, cwd ?? process.cwd(), signal);
      }

      // pi.exec's ExecOptions has no `env` field (confirmed against the
      // real, installed dist/core/exec.d.ts -- {signal?, timeout?, cwd?}
      // only), so WORK_TRACKER_AGENT=1 is set via the `env` coreutil as the
      // actual command, not via a (nonexistent) options.env.
      const result = await pi.exec(
        "env",
        ["WORK_TRACKER_AGENT=1", "python3", WORK_TRACKER_PATH, ...argv],
        { signal, ...(cwd ? { cwd } : {}) },
      );

      // `cited-by`'s exit 0/1 are its result (0 none cited / 1 cited by a
      // non-terminal item); exit 2 (store unreadable) and 75 (migration-lock
      // refusal) are errors, so only exit 1 returns instead of throwing.
      if (result.code !== 0 && !(typed.action === "cited_by" && result.code === 1)) {
        throw new Error(formatScriptFailure(result, "work_tracker.py"));
      }

      const text = result.stderr ? `${result.stdout}\n\n${result.stderr}` : result.stdout;

      return {
        content: [{ type: "text", text }],
        details: { stdout: result.stdout, stderr: result.stderr },
      };
    },
  });
}
