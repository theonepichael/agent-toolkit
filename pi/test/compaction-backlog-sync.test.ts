import { describe, expect, test } from "./helpers/tap";
import type { SessionCompactEvent } from "@earendil-works/pi-coding-agent";
import {
  COMPACTION_SUMMARY_ENTRY_TYPE,
  buildCompactionSummaryData,
  buildMergedNextSteps,
  parseBacklogListRaw,
} from "../extensions/compaction-backlog-sync";
import compactionBacklogSyncExtension from "../extensions/compaction-backlog-sync";

function makeEvent(details?: {
  readFiles?: string[];
  modifiedFiles?: string[];
}): SessionCompactEvent {
  return {
    type: "session_compact",
    compactionEntry: {
      type: "compaction",
      id: "e1",
      parentId: null,
      timestamp: "2026-08-31T12:00:00.000Z",
      summary: "did the thing",
      firstKeptEntryId: "e0",
      tokensBefore: 1000,
      details,
    },
    fromExtension: false,
    reason: "threshold",
    willRetry: false,
  };
}

describe("buildCompactionSummaryData", () => {
  test("carries summary, reason, timestamp, and file lists through", () => {
    const data = buildCompactionSummaryData(
      makeEvent({ readFiles: ["a.ts"], modifiedFiles: ["b.ts"] }),
    );
    expect(data).toEqual({
      summary: "did the thing",
      readFiles: ["a.ts"],
      modifiedFiles: ["b.ts"],
      reason: "threshold",
      timestamp: "2026-08-31T12:00:00.000Z",
    });
  });

  test("missing details defaults both file lists to empty arrays", () => {
    const data = buildCompactionSummaryData(makeEvent(undefined));
    expect(data.readFiles).toEqual([]);
    expect(data.modifiedFiles).toEqual([]);
  });
});

describe("parseBacklogListRaw", () => {
  test("skips the leading rev comment and parses tab-separated rows", () => {
    const stdout =
      "# rev=1727\nfoo\tin-progress\tDo the thing\nbar\tin-progress\tDo another thing\n";
    expect(parseBacklogListRaw(stdout)).toEqual([
      { slug: "foo", status: "in-progress", summary: "Do the thing" },
      { slug: "bar", status: "in-progress", summary: "Do another thing" },
    ]);
  });

  test("empty stdout yields no rows", () => {
    expect(parseBacklogListRaw("")).toEqual([]);
  });

  test("blank lines and slug-less rows are skipped", () => {
    const stdout = "# rev=1\n\n\tin-progress\tno slug\nfoo\tin-progress\tok\n";
    expect(parseBacklogListRaw(stdout)).toEqual([
      { slug: "foo", status: "in-progress", summary: "ok" },
    ]);
  });

  test("a row with fewer than three columns throws", () => {
    expect(() => parseBacklogListRaw("# rev=1\nfoo\tin-progress\n")).toThrow(/expected 3/);
    expect(() => parseBacklogListRaw("# rev=1\nfoo\tin-progress\n")).toThrow(/got 2/);
  });

  test("a row with more than three columns throws", () => {
    expect(() => parseBacklogListRaw("foo\tin-progress\tDo it\textra\n")).toThrow(/got 4/);
  });
});

describe("buildMergedNextSteps", () => {
  const data = {
    summary: "did the thing",
    readFiles: [],
    modifiedFiles: [],
    reason: "threshold" as const,
    timestamp: "2026-08-31T12:00:00.000Z",
  };

  test("empty existing next_steps: just the compaction block, no separator", () => {
    expect(buildMergedNextSteps("", data)).toBe(
      "From compaction (threshold, 2026-08-31T12:00:00.000Z):\ndid the thing",
    );
  });

  test("whitespace-only existing next_steps counts as empty", () => {
    expect(buildMergedNextSteps("   \n  ", data)).toBe(
      "From compaction (threshold, 2026-08-31T12:00:00.000Z):\ndid the thing",
    );
  });

  test("non-empty existing next_steps: existing text first, then separator, then compaction block", () => {
    const merged = buildMergedNextSteps("pick up from step 3", data);
    expect(merged).toBe(
      "pick up from step 3\n\n---\nFrom compaction (threshold, 2026-08-31T12:00:00.000Z):\ndid the thing",
    );
  });
});

interface ExecResult {
  code: number;
  stdout: string;
  stderr: string;
}

const COMPACTION_DATA = {
  summary: "did the thing",
  readFiles: [],
  modifiedFiles: [],
  reason: "threshold",
  timestamp: "2026-08-31T12:00:00.000Z",
};

const LIST_OK: ExecResult = {
  code: 0,
  stdout: "# rev=1\nfoo\tin-progress\tDo the thing\n",
  stderr: "",
};
const SHOW_OK: ExecResult = {
  code: 0,
  stdout: JSON.stringify({ id: "foo", next_steps: "old" }),
  stderr: "",
};
const UPDATE_OK: ExecResult = { code: 0, stdout: "ok", stderr: "" };

const FOOTER_NEXT = "[work_tracker] next: do the thing";
const FOOTER_REASON = "[work_tracker] reason=usage";
const FOOTER_TAIL = `${FOOTER_NEXT}\n${FOOTER_REASON}\n`;

function setup(results: { list?: ExecResult; show?: ExecResult; update?: ExecResult }) {
  let handler: ((args: string, ctx: any) => Promise<void>) | undefined;
  const notifications: Array<{ text: string; level: string }> = [];
  const execs: string[] = [];
  const uiCalls: string[] = [];
  let updatePatch: { next_steps?: string } | undefined;
  const mockPi = {
    on: () => {},
    registerCommand: (name: string, def: any) => {
      if (name === "backlog-sync") {
        handler = def.handler;
      }
    },
    exec: async (_cmd: string, argv: string[]) => {
      const sub = argv[3];
      execs.push(sub);
      if (sub === "list") return results.list ?? LIST_OK;
      if (sub === "show") return results.show ?? SHOW_OK;
      if (sub === "update") {
        updatePatch = JSON.parse(argv[5]) as { next_steps?: string };
        return results.update ?? UPDATE_OK;
      }
      throw new Error(`unexpected exec: ${argv.join(" ")}`);
    },
  } as any;
  compactionBacklogSyncExtension(mockPi);
  const ctx = {
    signal: undefined,
    sessionManager: {
      getEntries: () => [
        { type: "custom", customType: COMPACTION_SUMMARY_ENTRY_TYPE, data: COMPACTION_DATA },
      ],
    },
    ui: {
      notify: (text: string, level: string) => notifications.push({ text, level }),
      select: async (_q: string, labels: string[]) => {
        uiCalls.push("select");
        return labels[0];
      },
      confirm: async () => {
        uiCalls.push("confirm");
        return true;
      },
    },
  };
  const run = async () => {
    if (!handler) throw new Error("backlog-sync handler not registered");
    await handler("", ctx);
  };
  return { run, notifications, execs, uiCalls, getUpdatePatch: () => updatePatch };
}

type Site = "list" | "show" | "update";

async function failureNotices(site: Site, result: { stdout?: string; stderr: string }) {
  const scenario = setup({
    [site]: { code: 1, stdout: result.stdout ?? "", stderr: result.stderr },
  } as Parameters<typeof setup>[0]);
  await scenario.run();
  return scenario.notifications;
}

const BODY = "traceback: boom";
const VERBATIM_CASES: Array<[string, string]> = [
  ["partial next only", `${BODY}\n${FOOTER_NEXT}\n`],
  ["partial reason only", `${BODY}\n${FOOTER_REASON}\n`],
  ["whitespace-only advice", `${BODY}\n[work_tracker] next:   \n${FOOTER_REASON}\n`],
  [
    "long whitespace advice",
    `${BODY}\n[work_tracker] next:${" ".repeat(5000)}\n${FOOTER_REASON}\n`,
  ],
  ["missing space after next:", `${BODY}\n[work_tracker] next:do the thing\n${FOOTER_REASON}\n`],
  ["empty state", `${BODY}\n${FOOTER_NEXT}\n[work_tracker] reason=\n`],
  ["malformed state", `${BODY}\n${FOOTER_NEXT}\n[work_tracker] reason=Bad State\n`],
  [
    "wrong tag",
    `${BODY}\n[adversarial_review] next: do the thing\n[adversarial_review] reason=usage\n`,
  ],
  ["mixed tags next wrong", `${BODY}\n[adversarial_review] next: do the thing\n${FOOTER_REASON}\n`],
  ["mixed tags reason wrong", `${BODY}\n${FOOTER_NEXT}\n[adversarial_review] reason=usage\n`],
  ["fallback line", `${BODY}\n${FOOTER_NEXT}\n[work_tracker] fallback=usage\n`],
  ["reversed pair", `${BODY}\n${FOOTER_REASON}\n${FOOTER_NEXT}\n`],
  ["mid-text footer", `${BODY}\n${FOOTER_TAIL}trailing text\n`],
  ["trailing blank line", `${BODY}\n${FOOTER_TAIL}\n`],
  ["no footer", `${BODY}\n`],
];

async function checkNoticeContract(site: Site, defaultMessage: string) {
  const completeCases: Array<[string, string]> = [
    [BODY, `${BODY}\n${FOOTER_TAIL}`],
    [BODY, `${BODY}\n${FOOTER_NEXT}\n${FOOTER_REASON}`],
    [
      BODY,
      `${BODY}\n[work_tracker] next: reopen the closed blocker\n[work_tracker] reason=closed-blocker`,
    ],
    [BODY, `${BODY}\n${FOOTER_NEXT}\n[work_tracker] reason=state-2\n`],
    ["line 1\nline 2", `line 1\nline 2\n${FOOTER_TAIL}`],
  ];
  for (const [body, stderr] of completeCases) {
    expect(await failureNotices(site, { stderr })).toEqual([{ text: body, level: "error" }]);
  }

  // Leading whitespace before non-empty advice is still a complete footer.
  const padded = await failureNotices(site, {
    stderr: `${BODY}\n[work_tracker] next:   do the thing\n${FOOTER_REASON}\n`,
  });
  expect(padded).toEqual([{ text: BODY, level: "error" }]);

  // Footer-only stderr falls through to stdout, then the default message.
  expect(await failureNotices(site, { stdout: "stdout fallback", stderr: FOOTER_TAIL })).toEqual([
    { text: "stdout fallback", level: "error" },
  ]);

  const defaulted = await failureNotices(site, { stderr: FOOTER_TAIL });
  expect(defaulted).toHaveLength(1);
  expect(defaulted[0]?.level).toBe("error");
  expect(defaulted[0]?.text).toBe(defaultMessage);

  for (const [name, stderr] of VERBATIM_CASES) {
    expect({ name, notifications: await failureNotices(site, { stderr }) }).toEqual({
      name,
      notifications: [{ text: stderr, level: "error" }],
    });
  }
}

describe("backlog-sync failure notices", () => {
  test("list notice follows the footer contract", async () => {
    await checkNoticeContract("list", "work_tracker.py list failed");
  });

  test("show notice follows the footer contract", async () => {
    await checkNoticeContract("show", "work_tracker.py show failed");
  });

  test("update notice follows the footer contract", async () => {
    await checkNoticeContract("update", "work_tracker.py update failed");
  });
});

describe("backlog-sync input validation", () => {
  async function runValidControl(results: { list?: ExecResult; show?: ExecResult } = {}) {
    const scenario = setup(results);
    await scenario.run();
    expect(scenario.execs).toEqual(["list", "show", "update"]);
    expect(scenario.uiCalls).toEqual(["select", "confirm"]);
    expect(scenario.notifications.map((n) => n.level)).toEqual(["info"]);
    expect(scenario.notifications[0]?.text).toContain("foo");
    return scenario.getUpdatePatch()?.next_steps ?? "";
  }

  test("malformed list row is bad input and stops before show; valid and empty lists keep prior behavior", async () => {
    const malformedCases: Array<[string, string, number]> = [
      ["# rev=1\nfoo\tin-progress\n", "foo\tin-progress", 2],
      ["# rev=1\nfoo\tin-progress\tDo it\textra\n", "foo\tin-progress\tDo it\textra", 4],
    ];
    for (const [stdout, row, got] of malformedCases) {
      const bad = setup({ list: { code: 0, stdout, stderr: "" } });
      await bad.run();
      expect(bad.notifications).toHaveLength(1);
      expect(bad.notifications[0]?.level).toBe("error");
      expect(bad.notifications[0]?.text).toContain("bad input");
      expect(bad.notifications[0]?.text).toContain("list --raw");
      expect(bad.notifications[0]?.text).toContain(row);
      expect(bad.notifications[0]?.text).toContain(`got ${got}`);
      expect(bad.execs).toEqual(["list"]);
      expect(bad.uiCalls).toEqual([]);
    }

    const nextSteps = await runValidControl();
    expect(nextSteps.includes("old")).toBe(true);
    expect(nextSteps.includes("did the thing")).toBe(true);

    const emptySummary = await runValidControl({
      list: { code: 0, stdout: "# rev=1\nfoo\tin-progress\t\n", stderr: "" },
    });
    expect(emptySummary.includes("did the thing")).toBe(true);

    const empty = setup({ list: { code: 0, stdout: "# rev=1\n", stderr: "" } });
    await empty.run();
    expect(empty.notifications).toHaveLength(1);
    expect(empty.notifications[0]?.level).toBe("warning");
    expect(empty.execs).toEqual(["list"]);
    expect(empty.uiCalls).toEqual([]);
  });

  async function assertShowBadInput(show: ExecResult, expectedToken: string) {
    const bad = setup({ show });
    await bad.run();
    expect(bad.notifications).toHaveLength(1);
    expect(bad.notifications[0]?.level).toBe("error");
    expect(bad.notifications[0]?.text).toContain("bad input");
    expect(bad.notifications[0]?.text).toContain("show");
    expect(bad.notifications[0]?.text).toContain(expectedToken);
    expect(bad.execs).toEqual(["list", "show"]);
    expect(bad.uiCalls).toEqual(["select"]);
  }

  test("unparseable show JSON is bad input and issues no update", async () => {
    await assertShowBadInput({ code: 0, stdout: "not json at all", stderr: "" }, "JSON");
    await assertShowBadInput(
      {
        code: 0,
        stdout: `# rev=1\n${JSON.stringify({ id: "foo", next_steps: "old" })}`,
        stderr: "",
      },
      "JSON",
    );
    const nextSteps = await runValidControl();
    expect(nextSteps.includes("old")).toBe(true);
    expect(nextSteps.includes("did the thing")).toBe(true);

    const emptyNextSteps = await runValidControl({
      show: { code: 0, stdout: JSON.stringify({ id: "foo", next_steps: "" }), stderr: "" },
    });
    expect(emptyNextSteps.includes("did the thing")).toBe(true);
    expect(emptyNextSteps.startsWith("From compaction")).toBe(true);
  });

  test("non-object show JSON is bad input and issues no update", async () => {
    for (const stdout of ["null", "[1,2]", "42", "true"]) {
      await assertShowBadInput({ code: 0, stdout, stderr: "" }, "object");
    }
    await runValidControl();
  });

  test("show response missing next_steps is bad input and issues no update", async () => {
    await assertShowBadInput(
      { code: 0, stdout: JSON.stringify({ id: "foo" }), stderr: "" },
      "next_steps",
    );
    await runValidControl();
  });

  test("show response with wrong or missing id is bad input and issues no update", async () => {
    await assertShowBadInput(
      { code: 0, stdout: JSON.stringify({ id: "bar", next_steps: "old" }), stderr: "" },
      "id",
    );
    await assertShowBadInput(
      { code: 0, stdout: JSON.stringify({ next_steps: "old" }), stderr: "" },
      "id",
    );
    const deepId = `${"[".repeat(12000)}${"]".repeat(12000)}`;
    await assertShowBadInput(
      { code: 0, stdout: `{"id":${deepId},"next_steps":"old"}`, stderr: "" },
      "id",
    );
    await runValidControl();
  });

  test("show response with non-string next_steps is bad input and issues no update", async () => {
    await assertShowBadInput(
      { code: 0, stdout: JSON.stringify({ id: "foo", next_steps: ["old"] }), stderr: "" },
      "next_steps",
    );
    await assertShowBadInput(
      { code: 0, stdout: JSON.stringify({ id: "foo", next_steps: 5 }), stderr: "" },
      "next_steps",
    );
    await runValidControl();
  });
});
