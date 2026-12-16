/**
 * Shared output formatting for the Pi tool wrappers that run an agent-scripts
 * CLI, plus the failure-contract footer matcher used by compaction sync.
 *
 * Lives in a subdirectory, not directly in pi/extensions/: Pi loads every
 * top-level *.ts there as its own extension, and these helpers export no
 * factory function. A bare subdirectory with no index.ts/index.js/package.json
 * is skipped by Pi's one-level discovery scan; links.toml links this directory
 * with `dir = true`.
 */

/** Combine a script's streams: stdout first, stderr last so a footer stays last. */
export function formatScriptOutput(stdout: string, stderr: string): string {
  if (stdout === "") {
    return stderr;
  }
  if (stderr === "") {
    return stdout;
  }
  return `${stdout}\n\n${stderr}`;
}

/** Format a failed script run's streams, or name the script and exit code when it printed nothing. */
export function formatScriptFailure(
  result: { code: number; stdout: string; stderr: string },
  scriptName: string,
): string {
  const output = formatScriptOutput(result.stdout, result.stderr);
  return output !== "" ? output : `${scriptName} exited ${result.code}`;
}

const FOOTER_NEXT_PREFIX = "[work_tracker] next:";
const FOOTER_REASON_RE = /^\[work_tracker\] reason=[a-z][a-z0-9-]*$/;

function isWorkTrackerNextLine(line: string): boolean {
  if (!line.startsWith(FOOTER_NEXT_PREFIX)) {
    return false;
  }
  const rest = line.slice(FOOTER_NEXT_PREFIX.length);
  return rest.length > 0 && /\s/.test(rest.charAt(0)) && rest.trim() !== "";
}

/**
 * Remove one complete work_tracker failure-contract footer from the end of
 * `stderr`. Anything that is not exactly the final two footer lines — a
 * partial, malformed, wrong-tag, fallback=, reversed or mid-text footer, or no
 * footer at all — is returned unchanged verbatim.
 */
export function stripCompleteFooter(stderr: string): string {
  const lines = stderr.split("\n");
  let end = lines.length;
  if (end > 0 && lines[end - 1] === "") {
    end -= 1;
  }
  if (end < 2) {
    return stderr;
  }
  const nextLine = lines[end - 2]!;
  const reasonLine = lines[end - 1]!;
  if (!isWorkTrackerNextLine(nextLine) || !FOOTER_REASON_RE.test(reasonLine)) {
    return stderr;
  }
  return lines.slice(0, end - 2).join("\n");
}
