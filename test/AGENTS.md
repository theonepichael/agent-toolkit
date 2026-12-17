# test/ — agent notes

Only what is easy to get wrong here; general conventions are in the repo
root's `AGENTS.md` and `STYLE.md`.

## Every test runs in a sandbox, and it fails loudly when you leave it

The repo-root `conftest.py` applies to the whole suite, before any test
runs. It:

- redirects `HOME` to a throwaway directory,
- blocks every real `subprocess.Popen` (so `run`, `call` and
  `check_output` too),
- blocks writes, deletes, renames and `mkdir` under the **real**
  `~/.claude`, `~/.codex`, `~/.config`, `~/.local/state/agent-toolkit`, and
  `~/.agent-toolkit`,
- scrubs harness-injected git config environment variables (`GIT_CONFIG_COUNT`,
  `GIT_CONFIG_KEY_*`, `GIT_CONFIG_VALUE_*`, `GIT_CONFIG_PARAMETERS`) so
  harnesses like Copilot CLI do not leak settings like `safe.bareRepository=explicit`
  into test git queries.
- scrubs inherited `WORK_TRACKER_*` variables, except
  `WORK_TRACKER_RECAP_DISABLE`, so a setting exported by the calling shell
  (agents export `WORK_TRACKER_AGENT=1`) cannot change what a test sees.


The path guard resolves every path argument the way the kernel would —
relative and `..`-laden paths against the call's `dir_fd=` anchor (via the
platform fd link) or the process cwd, following symlink aliases — and
denies a resolved landing inside a guarded root. The sandboxed `HOME` is
still what keeps the *sandbox* itself off real state, so do not build test
paths from the real home.

One documented limit remains: on a platform with neither
`/proc/self/fd` nor `/dev/fd`, a `dir_fd=` call's relative path cannot be
resolved and is not checked.

A test that trips one of these dies with a `RuntimeError`, not a normal
assertion failure, and the message does not look like a missing-marker
problem — it looks like the code under test is broken. It is not. Add the
marker:

```python
@pytest.mark.allow_real_subprocess   # then say what it runs, and why that is safe
@pytest.mark.allow_production_paths  # also restores the real HOME for this test
```

Reach for a marker only when the test genuinely needs the real thing —
`test_pi_ts_checks.py` shelling out to `npm run` is the canonical case. Mocking
at the subprocess boundary is still the default; the markers are the
exception, and each one should carry a comment saying why.

Note the asymmetry: `allow_production_paths` also puts the **real** `HOME`
back for that test. It is not just a write permit.

## A test must be able to fail

These apply to every test, here and under `pi/test/` and `opencode/test/`.
A reviewer sends back a test that breaks one.

- **It fails without the change.** Every new test is run red against the
  pre-change code before it is kept, not only regression tests. A test
  that passes either way checks nothing. The usual trap is a test that
  asserts only silence (empty output, exit 0) or an unchanged file: old
  code that never ran the new path passes it too. Give it a positive
  control in the same run — something the new code *does* report or
  change — or delete it.
- **No real waiting.** No `time.sleep`, `asyncio.sleep` or `setTimeout`
  to let something happen, and no assertion on real elapsed time
  (`time.time`, `monotonic`, `perf_counter`). They are slow, and they
  flake on a loaded machine. Inject a clock or a fake, and drive it.
- **Assert structure, not prose.** Check exit codes, parsed fields, file
  contents, or a short stable token such as a key name or a dotted path.
  Don't assert a whole message sentence: any rewording breaks the test
  without changing behavior. A test of message wording itself is the
  exception. Its comment says what the wording protects — the
  harness-specific fact, or the instruction an agent acts on — not just
  that it is a wording test.
- **Test behavior, not the implementation.** An assertion that restates
  the code (the same constant, the same formula, a mock that returns what
  it is then asserted to return) passes whatever the code does.

`test_smell_ratchet.py` enforces the waiting and prose rules mechanically,
and its allowlist freezes the hits that predate it. It also carries the
sandbox-`HOME` rule: `patch.dict(os.environ, ..., clear=True)` must bind
`HOME` (after any `**` unpacking, which can override it), because clearing
it drops the sandbox and lets `Path.home()` resolve to the real home.
Clearing an entry means
making the assertion structural, not hiding it from the detector. None of
these count as a fix, because each passes the ratchet and leaves the test
weaker:
shortening a sentence below the detector's length, splitting it into
fragment asserts, moving it into a variable or building it by
concatenation, or swapping an exact check on formatted output or parsed
data (`assertEqual`, `toBe`, `toEqual`) for looser `assertIn` or
`toContain` checks. When the string is data — a path, a command line,
JSON, a function's exact output — or its wording is the point, keep the
entry, with a reason that says which.

## One directory, two styles — and they are not interchangeable

Every Python test module lives here now (moved 2026-09-18 off of
`agent-scripts/`, where `test_*.py` used to sit colocated with the modules
they covered — two homes for tests was the actual complaint; the fix was
consolidating the location, not the style below). `agent-scripts/` still
holds `test_*.py` test-support modules; those are helpers, not tests.

- **Most of `test/`** — pytest. Covers the top-level tooling: the
  installer, uninstall mode, lint gates, and the cross-harness guards.
- **The former `agent-scripts/test_*.py` files** (`test_work_tracker.py`,
  `test_grill.py`, `test_adversarial_review.py`, and the rest covering
  `agent-scripts/` modules) — standard library `unittest`, still
  deliberately dependency-free so those tools stay verifiable on a machine
  that has never run `uv sync`. Each does
  `sys.path.insert(0, str(Path(__file__).resolve().parent.parent /
  "agent-scripts"))` before importing its sibling production module — that
  line is why the file works both as `python3 test_X.py` from `test/` and
  under pytest from the repo root; don't delete it when editing one of
  these, and give a new one the same line rather than relying on being
  colocated.

  A file in this tier that wants pytest markers imports them through the
  stdlib-only shim, `from pytest_shim import pytest` (see
  `test/pytest_shim.py`), never a bare `import pytest` — under pytest the
  shim re-exports the real module; on a direct run it hands back an
  identity stand-in whose `mark.<anything>` accepts both bare and called
  decorator forms. The shim covers markers only: a file needing any other
  pytest API (fixtures, `pytest.raises`, annotations like
  `pytest.MonkeyPatch`) is not dependency-free and must keep a real
  `import pytest` — `test_settings_seed.py` is the current precedent.
  The contract is enforced by `test_every_direct_run_file_imports_without_pytest`
  in `test/test_direct_unittest_sandbox.py`, whose file set is discovered
  (every `test/test_*.py` whose `__main__` block calls
  `test_bootstrap.run_unittest_main`) rather than listed; its
  `KNOWN_EXCEPTIONS` entries are kept honest in both directions.

Both styles are collected by the same `uv run pytest` from the repo root
— `pyproject.toml` sets `testpaths = ["test", "scripts"]` (`scripts/` has
no `test_*.py` of its own; the entry currently collects nothing there) —
so the `conftest.py` guards above apply to the unittest-style files too
when they run that way, and — since the shared bootstrap below — when
they are run directly with `python3` as well.

## Both tiers share a common bootstrap

The safety machinery above lives in `agent-scripts/test_bootstrap.py`, not
in `conftest.py`: the sandboxed `HOME`, the guarded mutation-API patches,
and the activation flags. `conftest.py` only wires pytest to it (bootstrap
at import, then per-test guard activation honoring the markers), and each
unittest-style file calls `test_bootstrap.run_unittest_main()` from its
`__main__` block, so a direct run is sandboxed too:

- `HOME` is redirected to a throwaway sandbox directory before any test
  runs (also before any production module that bakes `Path.home()`-rooted
  constants is imported — that is why the `import test_bootstrap` line
  sits at the top of the file, not in `__main__`).
- Path mutation guards are active for both tiers: writes to `~/.claude`,
  `~/.codex`, `~/.config`, `~/.local/state/agent-toolkit`, and
  `~/.agent-toolkit` are blocked.

### Direct-run divergences from pytest

1. **Subprocess guard is off for direct runs**: plain unittest applies no
   marker machinery — under `pytest_shim` the marker decorators are
   accepted but inert, so `@pytest.mark.allow_real_subprocess` neither
   fails nor opts in — and the
   unittest-style tests frequently spawn subprocesses (`git`, child
   python interpreters). The sandboxed `HOME` limits blast radius.
2. **Path guard has no direct-run opt-out**: there is no
   `allow_production_paths` equivalent under plain unittest. Any test
   requiring access to real production paths must run under pytest.

## Regression markers

A regression test carries `@pytest.mark.regression(label, red)` where
`label` is a kebab-case name describing the regression itself (e.g.
`sandbox-guard-blocks-real-home-write`) and `red` is the verbatim pre-fix
failure string actually observed during the red run. Keep ticket linkage
in the backlog store, not in git history — the label is deliberately not
a ticket id. Enforced statically across `test/` via
`scripts/check_regressions.py`. Bare `@mark.regression` is disallowed.

## `scenarios.sh` is container-only

`test/run.sh` drives `test/scenarios.sh` inside throwaway Docker containers.
**Never run `scenarios.sh` directly on a real machine.** It mutates real
state, including a git-tracked file, and has already done so once.

## Ruff does not lint this directory

`pyproject.toml` sets `extend-exclude = ["**/test_*.py", "test/"]`. Test
files are lint-exempt but should still follow the same conventions as the
rest of the repo — type hints included.
