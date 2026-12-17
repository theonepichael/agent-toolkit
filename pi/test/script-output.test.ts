import { describe, expect, test } from "./helpers/tap";
import { spawnSync } from "node:child_process";
import { fileURLToPath } from "node:url";
import * as path from "node:path";
import * as fs from "node:fs";
import * as os from "node:os";
import { stripCompleteFooter } from "../extensions/script-lib/script-output";

// Repo root is two directories up from pi/test (pi/test -> pi -> repo).
const REPO_ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..", "..");
const WORK_TRACKER = path.join(REPO_ROOT, "agent-scripts", "work_tracker.py");

describe("stripCompleteFooter against a real work_tracker.py footer", () => {
  test("a footer really printed by work_tracker.py is stripped, body preserved", () => {
    // `add 'not-json'` fails at the JSON-parse boundary before any store
    // access, so it is a deterministic, store-independent body+footer failure.
    const tmpHome = fs.mkdtempSync(path.join(os.tmpdir(), "atk-footer-"));
    const run = spawnSync("python3", [WORK_TRACKER, "add", "not-json"], {
      encoding: "utf8",
      env: {
        ...process.env,
        AGENT_TOOLKIT_HOME: tmpHome,
        AGENT_TOOLKIT_TIMING: "0",
      },
    });
    try {
      expect(run.status).toBe(1);
      const stderr = run.stderr;
      // The producer's structured-stderr contract: the final two lines are a
      // complete footer. Assert that before stripping, so producer-format
      // drift fails this test rather than silently passing.
      const lines = stderr.replace(/\n$/, "").split("\n");
      expect(lines[lines.length - 2]).toMatch(/^\[work_tracker\] next: /);
      expect(lines[lines.length - 1]).toBe("[work_tracker] reason=invalid");
      // The pre-footer body survives intact: the stripped output equals the
      // captured body exactly (not just a substring of it).
      const body = lines.slice(0, -2).join("\n");
      expect(stripCompleteFooter(stderr)).toBe(body);
      expect(body).toContain("invalid JSON");
      expect(body).not.toContain("reason=");
    } finally {
      fs.rmSync(tmpHome, { recursive: true, force: true });
    }
  });
});
