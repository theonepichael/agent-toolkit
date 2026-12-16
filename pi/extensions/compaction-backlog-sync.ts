import { homedir } from "node:os";
import { join } from "node:path";
import type { ExtensionAPI, SessionCompactEvent } from "@earendil-works/pi-coding-agent";
import { stripCompleteFooter } from "./script-lib/script-output";

// Wraps agent-scripts/work_tracker.py's `update`, following the
// pi.exec/WORK_TRACKER_AGENT pattern set by work-tracker-tool.ts. See
// ~/.agent-toolkit/data/grill/pi-compaction-backlog-sync-spec.md for the full
// design and ~/.agent-toolkit/data/grill/pi-native-context-management-findings-critique-notes.md
// for why this never auto-writes: session_compact fires with no user
// present to resolve a target-item choice, confirm the merged text, or
// retry a failed write, so every work_tracker.py mutation here is triggered
// by the user explicitly running /backlog-sync, never by the hook itself.

const WORK_TRACKER_PATH = join(homedir(), ".agent-toolkit", "scripts", "work_tracker.py");

export const COMPACTION_SUMMARY_ENTRY_TYPE = "compaction-backlog-summary";

export interface CompactionSummaryData {
  summary: string;
  readFiles: string[];
  modifiedFiles: string[];
  reason: string;
  // SessionEntryBase.timestamp is a string, not a number, per the
  // installed package's dist/core/session-manager.d.ts (extensions.md's
  // inline example is stale on this field).
  timestamp: string;
}

/** Build the appendEntry payload from a session_compact event. */
export function buildCompactionSummaryData(event: SessionCompactEvent): CompactionSummaryData {
  const details = event.compactionEntry.details as
    { readFiles?: string[]; modifiedFiles?: string[] } | undefined;
  return {
    summary: event.compactionEntry.summary,
    readFiles: details?.readFiles ?? [],
    modifiedFiles: details?.modifiedFiles ?? [],
    reason: event.reason,
    timestamp: event.compactionEntry.timestamp,
  };
}

export interface BacklogListRow {
  slug: string;
  status: string;
  summary: string;
}

/**
 * Parse `work_tracker.py list --status in-progress --raw` stdout into rows.
 * Skips the leading `# rev=N` comment line and blank lines. Each remaining
 * line must have exactly three tab-separated columns; anything else is
 * rejected as bad input instead of filling missing columns with blanks.
 * The producer does not escape tabs or newlines in `summary`: a tab yields a
 * four-column row (rejected here); a newline splits the row, where a blank or
 * `#`-prefixed continuation is skipped, a three-column continuation can look
 * like a fabricated row, and any other continuation is rejected for its
 * column count.
 */
export function parseBacklogListRaw(stdout: string): BacklogListRow[] {
  return stdout
    .split("\n")
    .filter((line) => line.trim() !== "" && !line.startsWith("#"))
    .map((line) => {
      const columns = line.split("\t");
      if (columns.length !== 3) {
        throw new Error(`expected 3 tab-separated columns, got ${columns.length}: ${line}`);
      }
      const [slug, status, summary] = columns as [string, string, string];
      return { slug, status, summary };
    })
    .filter((row) => row.slug !== "");
}

/**
 * Build the merged next_steps text: existing text (if any), a separator,
 * then the compaction summary block. Never drops existing text --
 * work_tracker.py update's patch is a shallow replace, so this extension
 * owns not clobbering it.
 */
export function buildMergedNextSteps(
  existingNextSteps: string,
  data: CompactionSummaryData,
): string {
  const isoTimestamp = new Date(data.timestamp).toISOString();
  const compactionBlock = `From compaction (${data.reason}, ${isoTimestamp}):\n${data.summary}`;
  const trimmedExisting = existingNextSteps.trim();
  if (trimmedExisting === "") {
    return compactionBlock;
  }
  return `${trimmedExisting}\n\n---\n${compactionBlock}`;
}

interface WorkTrackerItem {
  id: string;
  next_steps: string;
}

function errorMessage(error: unknown): string {
  return error instanceof Error ? error.message : String(error);
}

/**
 * Parse `work_tracker.py show <slug>` stdout as the chosen backlog item's
 * record: a JSON object whose `id` matches the chosen slug and whose
 * `next_steps` is a string. `# rev=N` and other diagnostics go to stderr, so
 * stdout is pure JSON; any leading text is a format change and rejected.
 */
function parseShowItem(stdout: string, expectedSlug: string): WorkTrackerItem {
  let parsed: unknown;
  try {
    parsed = JSON.parse(stdout);
  } catch {
    throw new Error("unparseable JSON");
  }
  if (typeof parsed !== "object" || parsed === null || Array.isArray(parsed)) {
    throw new Error("expected a JSON object");
  }
  const record = parsed as Record<string, unknown>;
  if (typeof record.id !== "string" || record.id !== expectedSlug) {
    throw new Error(`id does not match ${expectedSlug}`);
  }
  if (typeof record.next_steps !== "string") {
    throw new Error("next_steps must be a string");
  }
  return { id: expectedSlug, next_steps: record.next_steps };
}

export default function (pi: ExtensionAPI) {
  pi.on("session_compact", async (event) => {
    pi.appendEntry(COMPACTION_SUMMARY_ENTRY_TYPE, buildCompactionSummaryData(event));
  });

  pi.registerCommand("backlog-sync", {
    description:
      "Merge the most recent compaction summary into a work_tracker.py backlog item's next_steps",
    handler: async (_args, ctx) => {
      const entries = ctx.sessionManager.getEntries();
      let latestData: CompactionSummaryData | undefined;
      for (const entry of entries) {
        if (entry.type === "custom" && entry.customType === COMPACTION_SUMMARY_ENTRY_TYPE) {
          latestData = entry.data as CompactionSummaryData;
        }
      }
      if (!latestData) {
        ctx.ui.notify("No compaction summary in this session yet", "warning");
        return;
      }

      const listResult = await pi.exec(
        "env",
        [
          "WORK_TRACKER_AGENT=1",
          "python3",
          WORK_TRACKER_PATH,
          "list",
          "--status",
          "in-progress",
          "--raw",
        ],
        { signal: ctx.signal },
      );
      if (listResult.code !== 0) {
        ctx.ui.notify(
          stripCompleteFooter(listResult.stderr) ||
            listResult.stdout ||
            "work_tracker.py list failed",
          "error",
        );
        return;
      }
      let rows: BacklogListRow[];
      try {
        rows = parseBacklogListRaw(listResult.stdout);
      } catch (error) {
        ctx.ui.notify(`bad input from work_tracker.py list --raw: ${errorMessage(error)}`, "error");
        return;
      }
      if (rows.length === 0) {
        ctx.ui.notify("No IN PROGRESS backlog items to sync into", "warning");
        return;
      }

      const labels = rows.map((row) => `${row.slug} — ${row.summary}`);
      const choiceLabel = await ctx.ui.select("Sync compaction summary into which item?", labels);
      if (choiceLabel === undefined || choiceLabel === null) {
        return;
      }
      const chosenIndex = labels.indexOf(choiceLabel);
      const chosen = rows[chosenIndex];
      if (!chosen) {
        return;
      }

      const showResult = await pi.exec(
        "env",
        ["WORK_TRACKER_AGENT=1", "python3", WORK_TRACKER_PATH, "show", chosen.slug],
        { signal: ctx.signal },
      );
      if (showResult.code !== 0) {
        ctx.ui.notify(
          stripCompleteFooter(showResult.stderr) ||
            showResult.stdout ||
            "work_tracker.py show failed",
          "error",
        );
        return;
      }
      let item: WorkTrackerItem;
      try {
        item = parseShowItem(showResult.stdout, chosen.slug);
      } catch (error) {
        ctx.ui.notify(`bad input from work_tracker.py show: ${errorMessage(error)}`, "error");
        return;
      }
      const mergedNextSteps = buildMergedNextSteps(item.next_steps, latestData);

      const confirmed = await ctx.ui.confirm(
        `Update ${chosen.slug}?`,
        `Current next_steps:\n${item.next_steps}\n\nNew next_steps:\n${mergedNextSteps}`,
      );
      if (!confirmed) {
        ctx.ui.notify("Cancelled", "info");
        return;
      }

      const updateResult = await pi.exec(
        "env",
        [
          "WORK_TRACKER_AGENT=1",
          "python3",
          WORK_TRACKER_PATH,
          "update",
          chosen.slug,
          JSON.stringify({ next_steps: mergedNextSteps }),
        ],
        { signal: ctx.signal },
      );
      if (updateResult.code !== 0) {
        ctx.ui.notify(
          stripCompleteFooter(updateResult.stderr) ||
            updateResult.stdout ||
            "work_tracker.py update failed",
          "error",
        );
        return;
      }

      ctx.ui.notify(`Synced into ${chosen.slug}`, "info");
    },
  });
}
