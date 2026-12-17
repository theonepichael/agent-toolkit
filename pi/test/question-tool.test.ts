import { mock } from "node:test";
import { afterEach, beforeEach, describe, expect, test } from "./helpers/tap";
import { visibleWidth } from "@earendil-works/pi-tui";
import {
  assertQuestions,
  formatAnswers,
  formatCancellation,
  MAX_HEADER_LENGTH,
  MAX_OPTIONS,
  MAX_QUESTIONS,
  MIN_OPTIONS,
  OTHER_LABEL,
  type QuestionSpec,
  ANSWER_CHANNEL_POLL_MS,
  answerChannelDir,
  parseChannelAnswer,
  takeChannelAnswer,
} from "../extensions/question-tool";
import { existsSync, mkdirSync, mkdtempSync, readFileSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import registerQuestionTool from "../extensions/question-tool";

function options(n: number): { label: string; description: string }[] {
  return Array.from({ length: n }, (_, i) => ({
    label: `Option ${i + 1}`,
    description: `What option ${i + 1} does`,
  }));
}

function question(overrides: Partial<QuestionSpec> = {}): QuestionSpec {
  return {
    question: "Merge to main, push, and clean up the worktree?",
    header: "Merge",
    options: options(2),
    ...overrides,
  };
}

describe("assertQuestions", () => {
  test("a well-formed single question passes", () => {
    expect(() => assertQuestions({ questions: [question()] })).not.toThrow();
  });

  test("questions must be a non-empty array", () => {
    expect(() => assertQuestions({ questions: [] })).toThrow(/questions must be a non-empty array/);
    // The model can also hand back a non-array; the schema should catch it,
    // but the helper is the thing under test and must not crash on it.
    expect(() => assertQuestions({ questions: undefined as unknown as QuestionSpec[] })).toThrow(
      /questions must be a non-empty array/,
    );
  });

  test("at most MAX_QUESTIONS questions", () => {
    const tooMany = Array.from({ length: MAX_QUESTIONS + 1 }, (_, i) =>
      question({ header: `H${i}` }),
    );
    expect(() => assertQuestions({ questions: tooMany })).toThrow(
      new RegExp(`at most ${MAX_QUESTIONS}`),
    );
    const atLimit = Array.from({ length: MAX_QUESTIONS }, (_, i) => question({ header: `H${i}` }));
    expect(() => assertQuestions({ questions: atLimit })).not.toThrow();
  });

  test("option count must be between MIN_OPTIONS and MAX_OPTIONS", () => {
    // A single option is not a choice, and zero is nothing to pick from --
    // both mean the model should have just stated its plan instead of asking.
    // Wording test: the error names the option-count bounds; that text is the
    // user-facing contract for this validation failure.
    for (const n of [0, 1, MAX_OPTIONS + 1]) {
      expect(() => assertQuestions({ questions: [question({ options: options(n) })] })).toThrow(
        new RegExp(`options must have between ${MIN_OPTIONS} and ${MAX_OPTIONS}`),
      );
    }
    for (const n of [2, 3, 4]) {
      expect(() =>
        assertQuestions({ questions: [question({ options: options(n) })] }),
      ).not.toThrow();
    }
  });

  test("the question text must not be empty", () => {
    expect(() => assertQuestions({ questions: [question({ question: "   " })] })).toThrow(
      /questions\[0\]: question must not be empty/,
    );
  });

  test("the header must not be empty and must stay short", () => {
    expect(() => assertQuestions({ questions: [question({ header: "" })] })).toThrow(
      /questions\[0\]: header must not be empty/,
    );
    const long = "x".repeat(MAX_HEADER_LENGTH + 1);
    // Wording test: the error names the header limit; that text is the
    // user-facing contract for this validation failure.
    expect(() => assertQuestions({ questions: [question({ header: long })] })).toThrow(
      new RegExp(`header must be at most ${MAX_HEADER_LENGTH} characters`),
    );
  });

  test("every option needs a label and a description", () => {
    const missingLabel = [
      { label: "  ", description: "d" },
      { label: "b", description: "d" },
    ];
    expect(() => assertQuestions({ questions: [question({ options: missingLabel })] })).toThrow(
      /questions\[0\]: options\[0\]\.label must not be empty/,
    );

    const missingDescription = [
      { label: "a", description: "d" },
      { label: "b", description: "" },
    ];
    expect(() =>
      assertQuestions({ questions: [question({ options: missingDescription })] }),
    ).toThrow(/questions\[0\]: options\[1\]\.description must not be empty/);
  });

  test("duplicate option labels are refused", () => {
    // The answer comes back by label, so two identical labels make "user
    // selected X" unresolvable.
    const dupes = [
      { label: "Yes", description: "do it" },
      { label: "Yes", description: "also do it" },
    ];
    expect(() => assertQuestions({ questions: [question({ options: dupes })] })).toThrow(
      /duplicate option labels/,
    );
  });

  test("the free-text option's label is reserved", () => {
    // It is appended to every list, so an option claiming it would render
    // twice and come back ambiguous.
    const collides = [
      { label: OTHER_LABEL, description: "collides with the built-in escape hatch" },
      { label: "Yes", description: "do it" },
    ];
    expect(() => assertQuestions({ questions: [question({ options: collides })] })).toThrow(
      /reserved for the free-text option/,
    );
  });

  test("the recommended option must be listed first", () => {
    // House rule: lead with the recommendation. A "(Recommended)" marker
    // sitting on option 3 is the exact failure this catches.
    const misplaced = [
      { label: "Rebase", description: "replay commits" },
      { label: "Merge (Recommended)", description: "keep history" },
    ];
    expect(() => assertQuestions({ questions: [question({ options: misplaced })] })).toThrow(
      /\(Recommended\) option must be listed first/,
    );

    const correct = [
      { label: "Merge (Recommended)", description: "keep history" },
      { label: "Rebase", description: "replay commits" },
    ];
    expect(() => assertQuestions({ questions: [question({ options: correct })] })).not.toThrow();
  });

  test("only one option may be marked recommended", () => {
    const two = [
      { label: "Merge (Recommended)", description: "keep history" },
      { label: "Rebase (Recommended)", description: "replay commits" },
    ];
    expect(() => assertQuestions({ questions: [question({ options: two })] })).toThrow(
      /only one option may be marked \(Recommended\)/,
    );
  });

  test("a question with no recommendation is still allowed", () => {
    expect(() => assertQuestions({ questions: [question()] })).not.toThrow();
  });

  test("the failing question is named by index", () => {
    const questions = [question(), question({ header: "", options: options(2) })];
    expect(() => assertQuestions({ questions })).toThrow(/questions\[1\]: header/);
  });

  test("headers must be distinct so answers can be told apart", () => {
    const questions = [question({ header: "Merge" }), question({ header: "Merge" })];
    expect(() => assertQuestions({ questions })).toThrow(/duplicate headers/);
  });
});

describe("formatAnswers", () => {
  test("a single choice reads as a selection, not a guess", () => {
    const text = formatAnswers([
      {
        header: "Merge",
        question: "Merge to main?",
        selected: ["Yes (Recommended)"],
        wasCustom: false,
      },
    ]);
    expect(text).toContain("Merge");
    expect(text).toContain("Yes (Recommended)");
    expect(text).not.toMatch(/cancel/i);
  });

  test("multi-select answers list every choice", () => {
    const text = formatAnswers([
      {
        header: "Cleanup",
        question: "What should happen next?",
        selected: ["Merge", "Push"],
        wasCustom: false,
      },
    ]);
    expect(text).toContain("Merge");
    expect(text).toContain("Push");
  });

  // Answer latency is the only signal available that separates a human
  // selection from a programmatically-driven one: a keypress from a hand and
  // a keypress from `herdr agent send-keys` arrive as identical terminal
  // input, and pi exposes nothing to tell them apart. Timing does separate
  // them, decisively. Measured 2026-09-02 against a real pi agent in a herdr
  // pane: send-keys answered a picker 182ms after the tool raised it (109ms
  // blocked->answered at the herdr layer, the send-keys call itself 2ms),
  // versus 17s and 36s for the two answers a human made the same evening.
  // Roughly two orders of magnitude apart, so a 1s threshold sits in empty
  // space -- nobody reads a commit diff and decides inside a second.
  test("an implausibly fast answer is called out as not human", () => {
    const text = formatAnswers([
      {
        header: "Commit",
        question: "Commit these changes?",
        selected: ["Yes, commit (Recommended)"],
        wasCustom: false,
        latencyMs: 182,
      },
    ]);
    expect(text).toContain("182ms");
    expect(text).toMatch(/implausibly fast/i);
    // The warning has to say what to DO, since the reader is usually a model
    // deciding whether it just received an approval.
    expect(text).toMatch(/not.*approval|do not treat/i);
  });

  test("a human-paced answer records its latency without crying wolf", () => {
    const text = formatAnswers([
      {
        header: "Commit",
        question: "Commit these changes?",
        selected: ["Yes, commit (Recommended)"],
        wasCustom: false,
        latencyMs: 17_000,
      },
    ]);
    expect(text).toContain("17.0s");
    expect(text).not.toMatch(/implausibly fast/i);
  });

  test("an answer with no recorded latency renders exactly as before", () => {
    const text = formatAnswers([
      {
        header: "Merge",
        question: "Merge to main?",
        selected: ["Yes"],
        wasCustom: false,
      },
    ]);
    expect(text).toBe('[Merge] Merge to main?\n  User selected: "Yes"');
  });

  test("free-text answers are marked as typed, not picked", () => {
    const text = formatAnswers([
      {
        header: "Merge",
        question: "Merge to main?",
        selected: ["hold off until Monday"],
        wasCustom: true,
      },
    ]);
    expect(text).toContain("hold off until Monday");
    expect(text).toMatch(/typed/i);
  });

  test("each question's answer appears on its own", () => {
    const text = formatAnswers([
      { header: "Merge", question: "Merge?", selected: ["Yes"], wasCustom: false },
      { header: "Push", question: "Push?", selected: ["No"], wasCustom: false },
    ]);
    expect(text).toContain("Merge");
    expect(text).toContain("Push");
    expect(text.split("\n").length).toBeGreaterThan(1);
  });
});

describe("formatCancellation", () => {
  test("cancellation is unmistakable and forbids inferring a choice", () => {
    const text = formatCancellation([]);
    expect(text).toMatch(/cancel/i);
    expect(text).toMatch(/did not|not an answer|do not/i);
  });

  test("a partial run reports what was answered but still reads as cancelled", () => {
    const text = formatCancellation([
      { header: "Merge", question: "Merge?", selected: ["Yes"], wasCustom: false },
    ]);
    expect(text).toMatch(/cancel/i);
    expect(text).toContain("Merge");
    expect(text).toMatch(/before cancelling|incomplete|partial/i);
  });
});

// ---------------------------------------------------------------------------
// Picker render caching.
//
// pi kills the session with an uncaughtException when a rendered line is wider
// than the terminal, so every component gets its width per render call and has
// to honour it. The picker is the one component in this tree that caches its
// rendered lines, and pi-tui never tells it a resize happened: TUI.start wires
// the terminal's resize handler to requestRender() (dist/tui.js), while
// TUI.invalidate() -- the only thing that reaches a component's invalidate() --
// is called from exactly one place, consumeCellSizeResponse, which fires on a
// cell-pixel-size report and not on a resize. So a cache that is cleared only
// by invalidate() and by local state changes survives a width change, and the
// picker keeps drawing at the width it first saw.
//
// A person reads this picker in a herdr pane, so stale lines are a real fault.
// ---------------------------------------------------------------------------

interface PickerComponent {
  render(width: number): string[];
  invalidate?(): void;
  handleInput?(data: string): void;
}

/** Drives the real `question` tool far enough to get its live picker component back. */
async function capturePicker(spec: QuestionSpec): Promise<PickerComponent> {
  const tools = new Map<string, { execute: (...a: never[]) => Promise<unknown> }>();
  registerQuestionTool({
    registerTool: (def: { name: string }) => tools.set(def.name, def as never),
  } as never);
  const tool = tools.get("question");
  if (!tool) throw new Error("question tool was never registered");

  let captured: PickerComponent | undefined;
  const ctx = {
    hasUI: true,
    mode: "tui",
    ui: {
      custom<T>(
        factory: (
          tui: unknown,
          theme: unknown,
          keybindings: unknown,
          done: (value: T) => void,
        ) => PickerComponent,
      ): Promise<T> {
        return new Promise<T>((resolve) => {
          // Plain passthrough colouring, so visibleWidth measures exactly the
          // characters the assertions care about.
          const theme = { fg: (_role: string, text: string) => text };
          captured = factory({ requestRender() {} }, theme, {}, resolve);
          resolve({ selected: [spec.options[0]!.label], wasCustom: false } as T);
        });
      },
    },
  };

  await tool.execute(
    ...(["call-1", { questions: [spec] }, undefined, undefined, ctx] as unknown as never[]),
  );
  if (!captured) throw new Error("ui.custom was never called");
  return captured;
}

describe("picker render caching", () => {
  test("renders every line within the width it was given", async () => {
    const picker = await capturePicker(question());
    for (const line of picker.render(80)) {
      expect(visibleWidth(line)).toBeLessThanOrEqual(80);
    }
  });

  test("a narrowing width re-renders instead of replaying the wider lines", async () => {
    const picker = await capturePicker(question());
    picker.render(80);
    // No invalidate() in between: pi-tui does not call one on a resize, so the
    // component has to notice the width itself.
    for (const line of picker.render(40)) {
      expect(visibleWidth(line)).toBeLessThanOrEqual(40);
    }
  });

  test("a widening width re-renders too, not just a narrowing one", async () => {
    const picker = await capturePicker(question());
    const narrow = picker.render(40);
    const wide = picker.render(100);
    expect(wide).not.toEqual(narrow);
    expect(visibleWidth(wide[0]!)).toBe(100);
  });

  test("an unchanged width still serves the cache", async () => {
    const picker = await capturePicker(question());
    const first = picker.render(80);
    expect(picker.render(80)).toBe(first);
  });
});

// ---------------------------------------------------------------------------
// Answer channel: `herdr_queue_runner.py answer` writes the foreman's decision
// to a per-call file and the open picker takes it, so nothing reads the screen.
// ---------------------------------------------------------------------------

const SESSION = "/home/u/.pi/agent/sessions/--home-u-repo--/2026-12-17T00-00-00-000Z_s.jsonl";

describe("answerChannelDir", () => {
  // The same literal is pinned in test_herdr_watch_answer.py: the hash is the
  // one contract the two sides share.
  test("hashes the session file to the shared 16-hex directory", () => {
    expect(answerChannelDir(SESSION, { AGENT_TOOLKIT_HOME: "/t" }, "/h")).toBe(
      "/t/data/question-answers/792b4ded1127585c",
    );
  });

  test("falls back to ~/.agent-toolkit without AGENT_TOOLKIT_HOME", () => {
    expect(answerChannelDir(SESSION, {}, "/h")).toBe(
      "/h/.agent-toolkit/data/question-answers/792b4ded1127585c",
    );
  });
});

function answerFile(answers: unknown[], overrides: Record<string, unknown> = {}): string {
  return JSON.stringify({
    version: 1,
    toolCallId: "call-1",
    answeredBy: "foreman",
    answers,
    ...overrides,
  });
}

describe("parseChannelAnswer", () => {
  const single = [question()];

  test("a listed label answers a single choice", () => {
    expect(
      parseChannelAnswer(answerFile([{ selected: ["Option 2"], custom: null }]), "call-1", single),
    ).toEqual({ ok: true, answers: [{ selected: ["Option 2"], wasCustom: false }] });
  });

  test("custom text answers through the free-text path", () => {
    expect(
      parseChannelAnswer(
        answerFile([{ selected: [], custom: " read the notes " }]),
        "call-1",
        single,
      ),
    ).toEqual({ ok: true, answers: [{ selected: ["read the notes"], wasCustom: true }] });
  });

  test("a multi-select comes back in option order", () => {
    const multi = [question({ multiSelect: true, options: options(3) })];
    expect(
      parseChannelAnswer(
        answerFile([{ selected: ["Option 3", "Option 1"], custom: null }]),
        "call-1",
        multi,
      ),
    ).toEqual({ ok: true, answers: [{ selected: ["Option 1", "Option 3"], wasCustom: false }] });
  });

  test("a multi-select may not repeat a label", () => {
    const multi = [question({ multiSelect: true, options: options(3) })];
    const raw = answerFile([{ selected: ["Option 1", "Option 1"], custom: null }]);
    expect(parseChannelAnswer(raw, "call-1", multi).ok).toBe(false);
  });

  test("refuses anything that does not answer exactly this call", () => {
    const cases: [string, string][] = [
      ["not json", "{"],
      ["wrong version", answerFile([{ selected: ["Option 1"] }], { version: 2 })],
      ["other call", answerFile([{ selected: ["Option 1"] }], { toolCallId: "call-2" })],
      ["not the foreman", answerFile([{ selected: ["Option 1"] }], { answeredBy: "user" })],
      ["too few answers", answerFile([])],
      ["unlisted label", answerFile([{ selected: ["Option 9"] }])],
      ["the free-text label", answerFile([{ selected: [OTHER_LABEL] }])],
      ["two labels for one choice", answerFile([{ selected: ["Option 1", "Option 2"] }])],
      ["nothing selected", answerFile([{ selected: [], custom: null }])],
      ["custom and labels", answerFile([{ selected: ["Option 1"], custom: "x" }])],
      ["blank custom", answerFile([{ selected: [], custom: "  " }])],
    ];
    for (const [name, raw] of cases) {
      const parsed = parseChannelAnswer(raw, "call-1", single);
      expect({ name, ok: parsed.ok }).toEqual({ name, ok: false });
    }
  });
});

describe("takeChannelAnswer", () => {
  let dir = "";
  beforeEach(() => {
    dir = mkdtempSync(join(tmpdir(), "qa-channel-"));
  });
  afterEach(() => rmSync(dir, { recursive: true, force: true }));

  test("no file yet is nothing to take", () => {
    expect(takeChannelAnswer(dir, "call-1", [question()])).toBeNull();
  });

  test("a valid file is taken and renamed to its receipt", () => {
    writeFileSync(join(dir, "call-1.json"), answerFile([{ selected: ["Option 1"], custom: null }]));
    expect(takeChannelAnswer(dir, "call-1", [question()])).toEqual([
      { selected: ["Option 1"], wasCustom: false },
    ]);
    expect(existsSync(join(dir, "call-1.json"))).toBe(false);
    expect(existsSync(join(dir, "call-1.taken"))).toBe(true);
  });

  test("a call id that is not a single file name is never used as one", () => {
    const outside = join(dir, "escape.json");
    writeFileSync(
      outside,
      answerFile([{ selected: ["Option 1"], custom: null }], { toolCallId: "x/../escape" }),
    );
    expect(takeChannelAnswer(join(dir, "x"), "../escape", [question()])).toBeNull();
    expect(existsSync(outside)).toBe(true);
    expect(existsSync(join(dir, "escape.taken"))).toBe(false);
  });

  test("an invalid file is replaced by a rejection holding the reason", () => {
    writeFileSync(join(dir, "call-1.json"), answerFile([{ selected: ["Option 9"] }]));
    expect(takeChannelAnswer(dir, "call-1", [question()])).toBeNull();
    expect(existsSync(join(dir, "call-1.json"))).toBe(false);
    expect(readFileSync(join(dir, "call-1.rejected"), "utf-8")).toContain("Option 9");
  });
});

describe("renderResult", () => {
  test("a foreman answer is marked as the foreman's", () => {
    type Rendered = { render(width: number): string[] };
    const tools = new Map<string, { renderResult: (...a: never[]) => Rendered }>();
    registerQuestionTool({
      registerTool: (def: { name: string }) => tools.set(def.name, def as never),
    } as never);
    const render = (answeredBy?: "foreman") => {
      const answers = [{ header: "H", question: "q", selected: ["Option 1"], wasCustom: false }];
      const result = { content: [], details: { cancelled: false, answers, answeredBy } };
      const theme = { fg: (_role: string, text: string) => text };
      const args = [result, {}, theme] as unknown as never[];
      return tools
        .get("question")!
        .renderResult(...args)
        .render(120)
        .join("\n");
    };
    expect(render("foreman")).toContain("(foreman)");
    expect(render()).not.toContain("(foreman)");
  });
});

type Done = (value: unknown) => void;
const ENTER = "\r";

/**
 * Runs the real tool in TUI mode. `keyboard(i, picker)` is what the person
 * does at picker i: press keys on it, or leave it open for the channel.
 * `sessionFile: null` runs a session with no file to key the channel on.
 */
async function runWithChannel(
  questions: QuestionSpec[],
  keyboard: (index: number, picker: PickerComponent) => void,
  sessionFile: string | null = SESSION,
): Promise<{ content: { text: string }[]; details: Record<string, unknown> }> {
  const tools = new Map<string, { execute: (...a: never[]) => Promise<unknown> }>();
  registerQuestionTool({
    registerTool: (def: { name: string }) => tools.set(def.name, def as never),
  } as never);
  const tool = tools.get("question")!;
  let picker = 0;
  const ctx = {
    hasUI: true,
    mode: "tui",
    sessionManager: { getSessionFile: () => sessionFile ?? undefined },
    ui: {
      custom<T>(
        factory: (
          tui: unknown,
          theme: unknown,
          keybindings: unknown,
          done: Done,
        ) => PickerComponent,
      ): Promise<T> {
        return new Promise<T>((resolve) => {
          const theme = { fg: (_role: string, text: string) => text };
          const component = factory({ requestRender() {} }, theme, {}, resolve as Done);
          keyboard(picker++, component);
        });
      },
    },
  };
  return (await tool.execute(
    ...(["call-1", { questions }, undefined, undefined, ctx] as unknown as never[]),
  )) as { content: { text: string }[]; details: Record<string, unknown> };
}

describe("the picker takes the foreman's answer file", () => {
  let home = "";
  let saved: string | undefined;
  beforeEach(() => {
    home = mkdtempSync(join(tmpdir(), "qa-home-"));
    saved = process.env.AGENT_TOOLKIT_HOME;
    process.env.AGENT_TOOLKIT_HOME = home;
    mock.timers.enable({ apis: ["setInterval"] });
  });
  afterEach(() => {
    mock.timers.reset();
    if (saved === undefined) delete process.env.AGENT_TOOLKIT_HOME;
    else process.env.AGENT_TOOLKIT_HOME = saved;
    rmSync(home, { recursive: true, force: true });
  });

  function writeAnswer(answers: unknown[]): string {
    const dir = answerChannelDir(SESSION);
    mkdirSync(dir, { recursive: true });
    writeFileSync(join(dir, "call-1.json"), answerFile(answers));
    return dir;
  }

  test("an open picker resolves from the file, attributed to the foreman", async () => {
    const dir = writeAnswer([{ selected: ["Option 2"], custom: null }]);
    const result = await runWithChannel([question()], () => {});
    expect(result.details.answeredBy).toBe("foreman");
    expect(result.content[0]!.text).toContain(
      'Foreman selected via herdr_queue_runner answer: "Option 2"',
    );
    expect(result.content[0]!.text).not.toContain("IMPLAUSIBLY FAST");
    expect(existsSync(join(dir, "call-1.taken"))).toBe(true);
  });

  test("an answer written after the picker opens is taken on the next poll", async () => {
    const result = await runWithChannel([question()], () => {
      void (async () => {
        await Promise.resolve(); // after the picker's first look found nothing
        writeAnswer([{ selected: ["Option 2"], custom: null }]);
        mock.timers.tick(ANSWER_CHANNEL_POLL_MS);
      })();
    });
    expect(result.details.answeredBy).toBe("foreman");
  });

  test("an unreadable channel leaves the keyboard working", async () => {
    // A file where the channel directory belongs: every look fails with ENOTDIR.
    mkdirSync(join(home, "data"), { recursive: true });
    writeFileSync(join(home, "data", "question-answers"), "not a directory\n");
    const result = await runWithChannel([question()], (_index, picker) => {
      mock.timers.tick(ANSWER_CHANNEL_POLL_MS * 2);
      picker.handleInput!(ENTER);
    });
    expect(result.details.answeredBy).toBeUndefined();
    expect(result.details.cancelled).toBe(false);
  });

  test("one file answers every question while the first picker is open", async () => {
    writeAnswer([
      { selected: ["Option 2"], custom: null },
      { selected: [], custom: "hold the push" },
    ]);
    const two = [question(), question({ header: "Push", question: "Push now?" })];
    const result = await runWithChannel(two, () => {});
    const answers = result.details.answers as { answeredBy?: string; selected: string[] }[];
    expect(answers.map((a) => [a.answeredBy, a.selected])).toEqual([
      ["foreman", ["Option 2"]],
      ["foreman", ["hold the push"]],
    ]);
  });

  test("the file resolves every question left, after keyboard answers", async () => {
    const two = [question(), question({ header: "Push", question: "Push now?" })];
    const result = await runWithChannel(two, (index, picker) => {
      if (index === 0) {
        picker.handleInput!(ENTER);
        writeAnswer([
          { selected: ["Option 1"], custom: null },
          { selected: [], custom: "hold the push" },
        ]);
      }
    });
    const answers = result.details.answers as { answeredBy?: string; selected: string[] }[];
    expect(answers.map((a) => [a.answeredBy ?? "user", a.selected])).toEqual([
      ["user", ["Option 1"]],
      ["foreman", ["hold the push"]],
    ]);
  });

  test("a keyboard answer wins and leaves a later file untaken", async () => {
    const result = await runWithChannel([question()], (_index, picker) => {
      picker.handleInput!(ENTER);
    });
    const dir = writeAnswer([{ selected: ["Option 2"], custom: null }]);
    mock.timers.tick(ANSWER_CHANNEL_POLL_MS * 4); // a leaked poll would take it now
    expect(result.details.answeredBy).toBeUndefined();
    expect(result.content[0]!.text).toContain('User selected: "Option 1"');
    expect(existsSync(join(dir, "call-1.json"))).toBe(true);
  });

  test("without a session file there is no channel", async () => {
    writeAnswer([{ selected: ["Option 2"], custom: null }]);
    const result = await runWithChannel(
      [question()],
      (_index, picker) => {
        mock.timers.tick(ANSWER_CHANNEL_POLL_MS * 4); // a channel would answer here
        picker.handleInput!(ENTER);
      },
      null,
    );
    expect(result.details.answeredBy).toBeUndefined();
  });
});
