import type { ExtensionAPI } from "@earendil-works/pi-coding-agent";

// Exit an unattended pi with code 1 when its run settles after a fatal turn
// error.
//
// pi keeps the process alive at the idle prompt after a provider usage-limit
// error (or any other fatal turn error) exhausts its auto-retries, so herdr
// only ever sees `idle` and a watcher has to infer the crash from pane text.
// Exiting makes the crash terminal instead: the worker's process is gone, so
// herdr stops listing it as idle, and the `[fatal-error-exit]` line below is
// left in the pane as the witness. Deaths with no witness at all (SIGKILL,
// OOM, a crash inside pi) never reach this handler.
//
// Detection is stateless and decision-point-local: `agent_settled` is the
// event pi's own docs name for "pi will not continue automatically" (the
// auto-retry machinery runs BEFORE it), and the verdict is read directly
// from the last assistant message's stopReason at that moment. An
// errored-then-retried-and-recovered run has a later successful assistant
// message as the last one, so nothing stale can misfire.
//
// Entry shape: `getEntries()` returns `SessionEntry` values, and a chat
// message is wrapped -- `{ type: "message", message: { role, stopReason, ... } }`.
// `role` and `stopReason` are NOT on the entry itself. Verified live against
// the installed bundle, and mirrored by pi's own footer, which iterates
// `entry.type === "message" && entry.message.role === "assistant"`. Reading
// `entry.role` returns undefined for every entry and silently disables this
// extension (the original bug this note records).
//
// Attended sessions are never touched: a human can switch models and
// continue. The gate is exactly PI_AGENT_UNATTENDED === "1", mirroring the
// repo's fail-closed convention (guard-rails.ts pins the same strictness).
//
// ctx.shutdown() cannot carry the signal -- both of its paths end in
// process.exit(0) (confirmed in the pi bundle) -- so the exit is made
// directly, after one synchronous stderr line. Session entries are
// persisted as they append, so a hard exit at a settled idle boundary loses
// nothing.

export interface FatalErrorExitDeps {
  exit: (code: number) => never;
  env: Record<string, string | undefined>;
  stderr: { write(text: string): unknown };
}

/** Exactly "1" -- anything else leaves the session attended (fail closed). */
const UNATTENDED = "1";

/**
 * The pane witness. Keep the leading bracketed token exactly 18 characters wide
 * if it is ever edited: short enough that no plausible pty width wraps it
 * mid-token, so a reader can match the token rather than the whole sentence.
 */
const SENTINEL = "[fatal-error-exit]";

export function registerFatalErrorExit(pi: ExtensionAPI, deps?: Partial<FatalErrorExitDeps>): void {
  const env = deps?.env ?? process.env;
  const exit = deps?.exit ?? ((code: number) => process.exit(code as never));
  const stderr = deps?.stderr ?? process.stderr;

  pi.on("agent_settled", async (_event, ctx) => {
    if (env.PI_AGENT_UNATTENDED !== UNATTENDED) return;
    // Filter-then-last over message entries: change/custom/log entries carry no
    // assistant message, and non-assistant messages may follow the last one.
    let last: { stopReason?: unknown } | undefined;
    for (const entry of ctx.sessionManager.getEntries()) {
      if (entry.type === "message" && entry.message.role === "assistant") {
        last = entry.message as { stopReason?: unknown };
      }
    }
    // Exact-string whitelist, type-checked: a non-string or absent
    // stopReason fails open. "aborted" is a deliberate abort, not a crash; any
    // future stopReason value also fails open until it is understood.
    if (!last || last.stopReason !== "error") return;
    const model = ctx.model ? `${ctx.model.provider}/${ctx.model.id}` : "unknown model";
    stderr.write(
      `${SENTINEL} run settled after a fatal turn error (${model}); ` +
        "exiting 1 so the worker visibly ends\n",
    );
    exit(1);
  });
}

export default function (pi: ExtensionAPI): void {
  registerFatalErrorExit(pi);
}
