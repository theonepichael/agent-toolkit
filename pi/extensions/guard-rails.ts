import { randomUUID } from "node:crypto";
import { appendFileSync, mkdirSync } from "node:fs";
import { homedir } from "node:os";
import path from "node:path";
import type { ExtensionAPI } from "@earendil-works/pi-coding-agent";
import { isToolCallEventType } from "@earendil-works/pi-coding-agent";

let enabled = true;
let effectiveCwd: string | null = null;

/**
 * True when no human is watching this session -- a swarm worker in its own
 * herdr tab, spawned with `--env PI_AGENT_UNATTENDED=1`.
 *
 * This does NOT disable guard-rails. It changes what the two interactive
 * confirmations do, and nothing else: `rm -rf` and `sudo` are BLOCKED instead
 * of asked about. Every other rule here -- protected-path writes, the
 * git-commit-on-main worktree policy, the shared guard verdicts -- stays
 * armed exactly as in an attended session.
 *
 * Blocking is what an unanswerable question should resolve to. Before this,
 * a worker reaching either dialog waited on a human who had not been told to
 * look, while herdr still reported it as working; the run stopped making
 * progress with no signal (observed live, 2026-09-02). A refusal the agent
 * can read is both safer and more useful than a dialog nobody answers. It is
 * the same conclusion the `!ctx.hasUI` branches below already reach, for the
 * same reason.
 *
 * Read from the environment here rather than imported from permission-gate.ts:
 * pi loads each extension separately, and a value shared across extension
 * files does not reliably reach the loaded instance -- proven live on
 * 2026-09-02, when /trust-session called both gates' exported setters and
 * neither loaded gate observed the change.
 */
export function isUnattended(): boolean {
  return process.env.PI_AGENT_UNATTENDED === "1";
}

/**
 * True in a foreman worker session: herdr_queue_runner.py launch sets
 * `AGENT_TOOLKIT_WORKER=<slug>` on the worker's tab. guard_rails.py then
 * applies the worker policy (agent-scripts/worker_policy.py), and a shared
 * guard that cannot answer here blocks instead of allowing: a worker's
 * guard failing open would hand it every foreman-only action.
 */
export function isWorkerSession(): boolean {
  return (process.env.AGENT_TOOLKIT_WORKER ?? "").trim() !== "";
}

/** Mirror guard_rails.py's worker row, best effort; empty target is never read. */
function auditNoVerdict(): void {
  const worker = (process.env.AGENT_TOOLKIT_WORKER ?? "").trim();
  if (!worker) return;
  const override = process.env.AGENT_TOOLKIT_HOME;
  if (override !== undefined && !path.isAbsolute(override)) return;
  const log = path.join(
    override || path.join(homedir(), ".agent-toolkit"),
    "data",
    "guard_rails_audit.jsonl",
  );
  const row = {
    ts: new Date().toISOString(),
    harness: "pi",
    tool: "",
    target: "",
    rule: "worker-guard-error",
    decision: "deny",
    worker,
    nonce: randomUUID().replace(/-/g, ""),
  };
  try {
    mkdirSync(path.dirname(log), { recursive: true });
    appendFileSync(log, `${JSON.stringify(row)}\n`);
  } catch {
    // Telemetry never changes the deny already on its way to the harness.
  }
}

/**
 * A worker with no verdict fails closed; `audit` is false when Python already
 * emitted a usable verdict, so one call is not reported twice.
 */
function noVerdict(why: string, audit = true): SharedVerdict | null {
  if (!isWorkerSession()) return null;
  if (audit) auditNoVerdict();
  return {
    decision: "deny",
    reason: `guard-rails could not decide (${why}); a worker session fails closed. Report this to the foreman.`,
  };
}

function parseVerdict(stdout: string): SharedVerdict | null {
  try {
    const parsed = JSON.parse(stdout) as Partial<SharedVerdict> | null;
    const decision = parsed?.decision;
    return decision === "allow" || decision === "deny" || decision === "warn"
      ? (parsed as SharedVerdict)
      : null;
  } catch {
    return null;
  }
}

/** Read-only view of the gate, so a caller (or a test) can confirm its state. */
export function isGuardRailsEnabled(): boolean {
  return enabled;
}

/** Read-only view of the effective cwd tracked from cwd-change events. */
export function getGuardEffectiveCwd(): string | null {
  return effectiveCwd;
}

export function resetGuardEffectiveCwd(): void {
  effectiveCwd = null;
}

// No exported setter on purpose. One used to live here ("Exported so
// trust-session.ts can flip this gate") -- but pi evaluates every extension
// in its own jiti registry, so trust-session's imported setter ran against a
// private copy and the loaded gate never saw the flip: /trust-session
// reported success while changing nothing (proven live 2026-09-02).
// Cross-extension toggling now arrives over the shared event bus below.

export function isDangerousRm(command: string): boolean {
  const rmMatches = command.matchAll(/\brm\s+([^;&|`$()]+)/gi);
  for (const match of rmMatches) {
    const args = match[1] ?? "";
    // Leading space so a `--` in first position splits like any other one:
    // everything after `--` is a file name, so "rm -- -rf" has no flags at all.
    const flagSection = ` ${args}`.split(/\s--\s/)[0] ?? args;
    const hasR =
      /(?:^|\s)-[a-zA-Z]*r/i.test(flagSection) || /(?:^|\s)--recursive\b/i.test(flagSection);
    const hasF = /(?:^|\s)-[a-zA-Z]*f/i.test(flagSection) || /(?:^|\s)--force\b/i.test(flagSection);
    if (hasR && hasF) return true;
  }
  return false;
}

export function isProtectedPath(filePath: string): boolean {
  const normalized = filePath.replace(/\\/g, "/");
  const segments = normalized.split("/").filter(Boolean);
  if (segments.length === 0) return false;
  const basename = segments[segments.length - 1]!;
  if (basename === ".env" || basename.startsWith(".env.")) return true;
  if (segments.includes(".git") || segments.includes("node_modules")) return true;
  return false;
}

// Question-answers data directory: kept as a local write check so a blocked
// write skips spawning the shared guard. A deterrent against a worker forging
// the foreman's answer file, not a security boundary.
function questionAnswersDir(env: NodeJS.ProcessEnv, home: string): string {
  const root = env.AGENT_TOOLKIT_HOME || path.join(home, ".agent-toolkit");
  return path.resolve(root, "data", "question-answers");
}

export function isQuestionAnswersPath(
  filePath: string,
  cwd = process.cwd(),
  env: NodeJS.ProcessEnv = process.env,
  home: string = homedir(),
): boolean {
  if (!filePath) return false;
  const stripped = filePath.startsWith("@") ? filePath.slice(1) : filePath;
  const expanded =
    stripped === "~"
      ? home
      : stripped.startsWith("~/")
        ? path.join(home, stripped.slice(2))
        : stripped;
  const target = path.resolve(cwd, expanded);
  const dir = questionAnswersDir(env, home);
  return target === dir || target.startsWith(dir + path.sep);
}

export function getGitCommitTarget(
  command: string,
  defaultCwd: string,
): { isCommit: boolean; cwd: string } {
  const subcommands = command.split(/[;&|\n]+/);
  // Tracks `cd` between subcommands: `cd <worktree> && git commit` runs the
  // commit in the worktree, not in the session cwd.
  let shellCwd = defaultCwd;
  for (const sub of subcommands) {
    const trimmed = sub.trim();

    const cd = trimmed.match(/^cd\s+(.+)$/i);
    if (cd) {
      const dir = (cd[1] ?? "").trim().replace(/^["']|["']$/g, "");
      // `cd -` (and a bare `cd`, which never matches here) has no target we
      // can resolve statically — leave the tracked cwd as it is.
      if (dir && dir !== "-") {
        shellCwd = path.isAbsolute(dir) ? dir : path.resolve(shellCwd, dir);
      }
      continue;
    }

    const match = trimmed.match(/\bgit(?:\.exe)?\b\s+(.*)/i);
    if (!match) continue;

    const rest = match[1] ?? "";
    const words = rest.split(/\s+/);
    let targetCwd = shellCwd;
    let isCommit = false;

    for (let i = 0; i < words.length; i++) {
      const w = words[i]!;
      if (w === "-C" && i + 1 < words.length) {
        const dir = words[i + 1]!.replace(/^["']|["']$/g, "");
        targetCwd = path.isAbsolute(dir) ? dir : path.resolve(shellCwd, dir);
        i++;
      } else if (w.startsWith("-C")) {
        const dir = w.slice(2).replace(/^["']|["']$/g, "");
        targetCwd = path.isAbsolute(dir) ? dir : path.resolve(shellCwd, dir);
      } else if (w.startsWith("-")) {
        continue;
      } else {
        if (w.toLowerCase() === "commit") {
          isCommit = true;
        }
        break;
      }
    }

    if (isCommit) {
      return { isCommit: true, cwd: targetCwd };
    }
  }
  return { isCommit: false, cwd: defaultCwd };
}

async function currentGitBranch(pi: ExtensionAPI, cwd: string): Promise<string | null> {
  try {
    const result = await pi.exec("git", ["branch", "--show-current"], { cwd, timeout: 2000 });
    if (result.code === 0) {
      const branch = result.stdout.trim();
      return branch || null;
    }
  } catch {
    // Not a git repo or git not available
  }
  return null;
}

// R2/R3 (main-checkout writes, stale worktree base) and the bash-family
// core.hooksPath-override companion check live in agent-scripts/
// guard_rails.py so all five harnesses share one source of truth. The rm -rf
// / sudo / protected-path / git-commit rules above stay here: they need
// ctx.ui.confirm(), which a subprocess cannot do. The git-commit-on-main
// rule above is the same proven-bypassable shell-string parser this item
// replaced with a real git hook for every other harness -- it stays here,
// unmodified, as a non-authoritative accidental-catch layer (see
// meta-git-commit-main-guard-mechanism's spec: no anchoring choice avoids
// trading a bypass for a false positive, so it isn't worth trying to fix).
// The companion check's own known gaps (git commit -n not checked, no full
// shell-evaluation of .git/config writes) are documented on
// evaluate_bash_override's docstring in guard_rails.py.
type SharedVerdict = { decision: "allow" | "deny" | "warn"; reason?: string };

async function runSharedGuard(pi: ExtensionAPI, flags: string[]): Promise<SharedVerdict | null> {
  try {
    const result = await pi.exec(
      "python3",
      [`${process.env.HOME}/.agent-toolkit/scripts/guard_rails.py`, "--harness", "pi", ...flags],
      { timeout: 5000 },
    );
    if (result.code !== 0) {
      return noVerdict(`guard exited ${result.code}`, parseVerdict(result.stdout) === null);
    }
    const verdict = parseVerdict(result.stdout);
    if (verdict === null) return noVerdict("guard returned no decision");
    return verdict;
  } catch (err) {
    // Fail open in an interactive session: a guard that cannot answer must
    // not block the loop. A worker session fails closed instead.
    return noVerdict(err instanceof Error ? err.message : "guard error");
  }
}

function sharedGuard(pi: ExtensionAPI, tool: string, filePath: string) {
  return runSharedGuard(pi, ["--tool", tool, "--cwd", path.dirname(filePath), "--path", filePath]);
}

// Bash-family companion check (core.hooksPath override/redirect, --no-verify,
// direct .git/config writes) -- see agent-scripts/guard_rails.py's module
// docstring for the full rule. The hook-defeat checks fire only on a
// protected branch; the question-answers command deny fires everywhere; the
// worker policy fires in a foreman worker session.
function sharedBashGuard(pi: ExtensionAPI, cwd: string, command: string) {
  return runSharedGuard(pi, ["--tool", "bash", "--cwd", cwd, "--command", command]);
}

/** The path a read-family tool actually opens. The cwd extension rewrites
 * relative paths and leaves `~` literal (or embedded after a cwd prefix), so
 * normalise both here before handing the path to the shared guard. */
export function readTarget(filePath: unknown, cwd: string): string {
  const given = typeof filePath === "string" && filePath.trim() ? filePath.trim() : cwd;
  // Pi supplies a literal leading tilde; cwd.ts resolves relative paths but
  // does not expand tildes (pi/extensions/cwd.ts:277-283).
  const expanded =
    given === "~"
      ? homedir()
      : given.startsWith("~/")
        ? path.join(homedir(), given.slice(2))
        : given;
  return path.isAbsolute(expanded) ? path.resolve(expanded) : path.resolve(cwd, expanded);
}

/** The path a write/edit tool opens, for the shared guard. An absolute path
 * is passed through byte-for-byte so its previous behavior is unchanged. A
 * relative path resolves against the active session cwd; after a cwd change
 * the cwd extension rewrites it as a plain root-relative path, while before
 * that pi itself expands a leading tilde. */
function writeTarget(filePath: string, cwd: string, cwdChanged: boolean): string {
  if (
    !filePath ||
    path.isAbsolute(filePath) ||
    filePath.startsWith("@") ||
    filePath.startsWith("file://")
  ) {
    return filePath;
  }
  const normalized = filePath.replace(/[\u00A0\u2000-\u200A\u202F\u205F\u3000]/g, " ");
  if (!cwdChanged && (normalized === "~" || normalized.startsWith("~/"))) {
    return path.resolve(normalized === "~" ? homedir() : path.join(homedir(), normalized.slice(2)));
  }
  return path.resolve(cwd, normalized);
}

export default function (pi: ExtensionAPI) {
  // /trust-session broadcasts here (see its comment
  // for why the channel name is a duplicated literal rather than an import).
  // The listener mutates the same module-level `enabled` the tool_call
  // handler reads. Malformed payloads are ignored: a wrong shape must never
  // silently disarm (or spuriously re-arm) the gate.
  pi.events.on("session-trust-changed", (data) => {
    const trusted = (data as { trusted?: unknown } | null | undefined)?.trusted;
    if (typeof trusted === "boolean") enabled = !trusted;
  });

  pi.events.on("cwd-change", (data) => {
    const next = (data as { cwd?: unknown } | null | undefined)?.cwd;
    if (typeof next === "string" && next.length > 0) {
      effectiveCwd = next;
    }
  });

  pi.on("tool_call", async (event, ctx) => {
    if (!enabled) return undefined;
    const activeCwd = effectiveCwd ?? ctx.cwd;
    const guardRailsOff = process.env.GUARD_RAILS_OFF === "1";

    // Bash guard rails
    if (isToolCallEventType("bash", event)) {
      const command = event.input.command;

      // rm -rf confirmation gate
      if (isDangerousRm(command)) {
        if (!ctx.hasUI || isUnattended()) {
          return {
            block: true,
            reason: isUnattended()
              ? "rm -rf blocked: no human is watching this session to confirm it. Start in a fresh mktemp -d directory instead of clearing an old one."
              : "rm -rf blocked (no UI for confirmation in headless mode)",
          };
        }
        const ok = await ctx.ui.confirm("⚠️ rm -rf", `Allow destructive command?\n\n  ${command}`);
        if (!ok) {
          return { block: true, reason: "rm -rf blocked by user" };
        }
      }

      // sudo confirmation gate
      if (/\bsudo\b/i.test(command)) {
        if (!ctx.hasUI || isUnattended()) {
          return {
            block: true,
            reason: isUnattended()
              ? "sudo blocked: no human is watching this session to confirm it"
              : "sudo blocked (no UI for confirmation in headless mode)",
          };
        }
        const ok = await ctx.ui.confirm("⚠️ sudo", `Allow privileged command?\n\n  ${command}`);
        if (!ok) {
          return { block: true, reason: "sudo blocked by user" };
        }
      }

      // git commit on main/master — worktree policy
      const gitCommit = getGitCommitTarget(command, activeCwd);
      if (gitCommit.isCommit) {
        const branch = await currentGitBranch(pi, gitCommit.cwd);
        if (branch === "main" || branch === "master") {
          return {
            block: true,
            reason: `git commit blocked on '${branch}' branch. House policy: never commit directly to main. Use a worktree or create a feature branch.`,
          };
        }
      }

      const bashVerdict = await sharedBashGuard(pi, activeCwd, command);
      if (bashVerdict?.decision === "deny") {
        return { block: true, reason: bashVerdict.reason ?? "Blocked by guard-rails" };
      }

      return undefined;
    }

    // Read-family calls are checked only by the shared guard: unmarked
    // sessions get its fast-path allow, marked worker sessions get the
    // verifier-token-directory deny. grep's path is optional and defaults
    // to its search root, which is the session's effective cwd.
    if (isToolCallEventType("read", event) || isToolCallEventType("grep", event)) {
      // A non-worker read is unconditionally allowed; do not pay for a
      // subprocess on every ordinary read (the brief's worker-only routing).
      if (!isWorkerSession()) return undefined;
      const supplied: unknown = event.input.path;
      const blank =
        supplied === undefined ||
        supplied === null ||
        (typeof supplied === "string" && !supplied.trim());
      const target =
        typeof supplied === "string" && !blank
          ? readTarget(supplied, activeCwd)
          : event.toolName === "grep" && blank
            ? readTarget(supplied, activeCwd)
            : "";
      const verdict = await runSharedGuard(pi, [
        "--tool",
        event.toolName,
        "--cwd",
        activeCwd,
        "--path",
        target,
      ]);
      if (verdict?.decision === "deny") {
        return { block: true, reason: verdict.reason ?? "Blocked by guard-rails" };
      }
      return undefined;
    }

    // Write/edit guard rails
    if (isToolCallEventType("write", event) || isToolCallEventType("edit", event)) {
      const filePath = event.input.path as string;
      if (!guardRailsOff && isQuestionAnswersPath(filePath, activeCwd)) {
        return {
          block: true,
          reason: "Writes into the question-answers data directory are blocked by guard-rails",
        };
      }
      if (isProtectedPath(filePath)) {
        if (ctx.hasUI) {
          ctx.ui.notify(`Blocked write to protected path: ${filePath}`, "warning");
        }
        return { block: true, reason: `Path "${filePath}" is protected by guard-rails` };
      }

      const cwdChanged = activeCwd !== ctx.cwd;
      const target = writeTarget(filePath, activeCwd, cwdChanged);
      const verdict = await sharedGuard(pi, "write", target);
      if (verdict?.decision === "deny") {
        return { block: true, reason: verdict.reason ?? "Blocked by guard-rails" };
      }
      if (verdict?.decision === "warn" && ctx.hasUI && verdict.reason) {
        ctx.ui.notify(verdict.reason, "warning");
      }
    }

    return undefined;
  });

  pi.registerCommand("guard-rails", {
    description: "Toggle guard-rails for this session (or: /guard-rails [on|off|status])",
    handler: async (args, ctx) => {
      const mode = args.trim().toLowerCase();
      if (mode === "status") {
        ctx.ui.notify(`Guard rails is ${enabled ? "enabled" : "disabled"}`, "info");
        return;
      }
      if (mode === "on" || mode === "enable") {
        enabled = true;
      } else if (mode === "off" || mode === "disable") {
        enabled = false;
      } else {
        enabled = !enabled;
      }
      if (enabled) {
        ctx.ui.notify("Guard rails enabled", "info");
      } else {
        ctx.ui.notify("Guard rails disabled", "warning");
      }
    },
  });
}
