# Measuring skill latency

Set `AGENT_TOOLKIT_TIMING=1` in the environment of the harness running your
skills. Instrumented `work_tracker.py` and `adversarial_review.py` calls append
JSONL to `$XDG_STATE_HOME/agent-toolkit/timing.jsonl`, defaulting to
`~/.local/state/agent-toolkit/timing.jsonl`. Unset the variable to stop recording.
For example, to measure a dashboard call:

```sh
AGENT_TOOLKIT_TIMING=1 python3 ~/.agent-toolkit/scripts/work_tracker.py render
```

Each record has `name`, `started_at`, `duration_seconds`, `outcome`, `pid`,
`trace_id`, `span_id`, and `parent_id`. Command records name the script and
subcommand; adversarial-review backend records identify the backend and candidate
order; subprocess attempt records include attempt number and exit code when
available. Timeout attempts remain visible even when a retry succeeds. Records
exclude arguments, prompts, outputs, item contents, and exception messages.
Timing is opt-in and best-effort: it never changes an exit code. One output
path does read it -- `work_tracker.py render` takes a bounded, read-only tail of
this log and prints extra adversarial-review backend-health warnings from it: a
review failure rate (so fast recap calls cannot mask review failures) and a
p90 wall-time regression against that backend's own earlier attempts. Both
review signals count only attempts from the last 24 hours, so a backend with no
attempts in that window reports nothing -- the p90 comparison needs twenty
attempts inside the window, so a backend reviewed less than about twenty times
a day gets only any failure-rate signal.

The script span measures `main()`, including argument parsing, but excludes
Python startup and imports. Command, preparation, backend, and attempt spans
are nested: **do not add their durations together**. Each backend candidate
contains its attempts; increasing candidate numbers expose fallback and
increasing attempt numbers expose retries. The shared subprocess instrumentation
also covers adversarial-review's custom opencode path. Detached recap children have
separate traces; their time is not dashboard latency. Other scripts using the
shared backend runner can emit standalone attempt spans.

Compare a script span with its enclosing session tool-call interval to locate
waits outside the script. Approval time, shell startup, output transport and
agent scheduling are not measured by these records. Once the log grows past
20 MiB, the next record first moves it to `timing.jsonl.1` (one old
generation is kept; the previous `.1` is replaced). Remove or archive both
files when finished. New log files are created with mode 0600.
