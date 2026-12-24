#!/usr/bin/env python3
"""Keep the adversarial-review guidance copies in sync.

The adversarial-review contract lives in five hand-maintained copies
(claude/commands/adversarial-review.md plus four sibling skill/command forms).
They have drifted before and each drift caused a real bug. This test asserts
every copy still carries the required contract markers, so a future edit to
one copy that forgets the model-pool rotation / no-pool safety net fails
loudly here. The single-source generator (gen_adversarial_review.py)
is meant to replace these copies eventually; until then this holds the line.
"""

from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent

# Every copy must carry all of these markers. Keep in sync with
# claude/commands/adversarial-review.md (the canonical copy).
REQUIRED_MARKERS = (
    # rejected feedback remains a review-payload constraint, not debris
    "considered and rejected",
    "preserves a real `## Rejected Feedback` section",
    # rounds sharing a run id rotate across backends and their model pools
    "Rounds rotate across backends and their model pools on their own",
    # naming a backend or pinning a pool index opts out of that rotation
    "either one turns rotation off",
    # pools must not share a model family, checked by probe
    "the pools must not share a family",
    # the caller-check rule for tooling-script changes
    "Caller check for tooling changes",
    # the backlog-recording step
    "Recording it in the backlog",
    # the plan-file path convention callers (backlog-item.md, grill-me.md,
    # spec.md) depend on
    "~/.agent-toolkit/data/grill/<topic-slug>-plan.md",
    # the critique-notes companion-file path convention those same callers
    # depend on
    "-critique-notes.md",
    # a model the user names must not be overridden by --model-index
    "Pinning a model the user names",
    # a failure's footer names the one retry, and the skill follows next: once
    "follow its `next:` line once",
    # a grounded run denied a tool falls back to text-only, never to
    # loosened permissions
    "never loosen the backend's permissions",
    # finalize binds the notes to the saved plan's bytes, and never binds a
    # revision that is not on disk
    "do not bind",
)

# Finalize binds the critique-notes file to the saved plan's content hash —
# backlog-item's resume check trusts only a binding that still matches. Five
# copies run the script; pi's names its native tool's action, because
# adversarial_review.py is deliberately off pi's bash allowlist.
BIND_NOTES_MARKERS = {
    "copilot/skills/adversarial-review/SKILL.md": (
        "the `bind-notes` command above",
    ),
    "pi/prompts/adversarial-review.md": ("`adversarial_review` tool's `bind-notes` action",),
    "pi/skills/adversarial-review/SKILL.md": (
        "`adversarial_review` tool's `bind-notes` action",
    ),
}
DEFAULT_BIND_NOTES_MARKERS = ("adversarial_review.py bind-notes <plan path>",)

# The usage block and the loop's per-round call are the two sections whose
# form is genuinely per-harness: five copies show runnable commands naming
# the CLI flags, while pi's name the tool's parameters instead, because pi
# calls the native adversarial_review tool rather than shelling out. Both forms
# keep the model-index knob in the usage block (a manual pin), while the
# loop's per-round call passes only the run id, which drives backend
# rotation — these are the markers for it. Everything else in REQUIRED_MARKERS is identical across
# every copy and stays there.
MODEL_INDEX_MARKERS = {
    "pi/prompts/adversarial-review.md": (
        "modelIndex",
        "runId = <run_id> # one call; rotates backends per runId",
    ),
    "pi/skills/adversarial-review/SKILL.md": (
        "modelIndex",
        "runId = <run_id> # one call; rotates backends per runId",
    ),
}
DEFAULT_MODEL_INDEX_MARKERS = (
    "[--model-index N]",
    "--run-id <run_id> # one call; rotates backends per run-id",
)

# The loop used to pass a per-round pool index, which kept every round on one
# backend (one model family) and needed a no-pool retry branch. Both are gone:
# a copy still carrying either would undo backend rotation.
FORBIDDEN_MARKERS = (
    "--model-index <round - 1>",
    "modelIndex = <round - 1>",
    "retry, no index",
)

# Resolving the target plan reaches for a grill session's `plan_path`. Five
# copies say so as a `grill.py show` CLI invocation; pi's names its native
# `grill` tool's `show` action instead, because grill.py is not on
# pi/extensions/permission-gate.ts's bash allowlist — a bash call to it there
# stalls on a confirmation prompt or fails outright headless.
GRILL_LOOKUP_MARKERS = {
    "pi/prompts/adversarial-review.md": ("`grill` tool's `show` action",),
    "pi/skills/adversarial-review/SKILL.md": ("`grill` tool's `show` action",),
}
DEFAULT_GRILL_LOOKUP_MARKERS = ("`grill.py show`",)

# The focus-hints mechanism (callers + risk areas). Seven copies pass it as
# the script's flag; pi's name the native tool's `focusFile` parameter.
FOCUS_FILE_MARKERS = {
    "pi/prompts/adversarial-review.md": ("focusFile = <that path>",),
    "pi/skills/adversarial-review/SKILL.md": ("focusFile = <that path>",),
}
DEFAULT_FOCUS_FILE_MARKERS = ("--focus-file",)

# The bash usage block is the quick reference agents copy commands from, so it
# lists every subcommand and the flags the loop depends on. `detect` defaults
# to the text-only contract while reviews are grounded by default, so the
# copies point at `detect --mode grounded`. Pi's copies drive the native tool,
# whose actions are described in prose and whose detect takes mode grounded.
USAGE_MARKERS = {
    "pi/prompts/adversarial-review.md": ("`detect` with `mode` `grounded`",),
    "pi/skills/adversarial-review/SKILL.md": ("`detect` with `mode` `grounded`",),
}
DEFAULT_USAGE_MARKERS = (
    "adversarial_review.py detect --mode grounded",
    "adversarial_review.py probe",
    "--run-id <run_id>",
    "adversarial_review.py check-notes",
)

COPIES = (
    "claude/commands/adversarial-review.md",
    "opencode/command/adversarial-review.md",
    "opencode/skills/adversarial-review/SKILL.md",
    "copilot/skills/adversarial-review/SKILL.md",
    "agy/skills/adversarial-review/SKILL.md",
    "pi/prompts/adversarial-review.md",
    "pi/skills/adversarial-review/SKILL.md",
    "codex/skills/adversarial-review/SKILL.md",
)


def missing_markers(rel_path: str, text: str) -> list[str]:
    """Return the contract markers absent from one copy's ``text``.

    Shared with ``test/test_gen_adversarial_review.py``'s end-to-end
    check so the marker logic has one source of truth.

    Markers are matched whitespace-insensitively: gen_adversarial_review.py
    reflows every prose paragraph with textwrap.fill, so any phrase can be
    split across a line break depending on unrelated wording elsewhere in
    the paragraph. Matching on collapsed whitespace checks the contract
    wording itself, not where the wrapper happened to break a line.
    """
    index_markers = MODEL_INDEX_MARKERS.get(rel_path, DEFAULT_MODEL_INDEX_MARKERS)
    grill_markers = GRILL_LOOKUP_MARKERS.get(rel_path, DEFAULT_GRILL_LOOKUP_MARKERS)
    bind_markers = BIND_NOTES_MARKERS.get(rel_path, DEFAULT_BIND_NOTES_MARKERS)
    focus_markers = FOCUS_FILE_MARKERS.get(rel_path, DEFAULT_FOCUS_FILE_MARKERS)
    usage_markers = USAGE_MARKERS.get(rel_path, DEFAULT_USAGE_MARKERS)
    flat_text = " ".join(text.split())
    return [
        m
        for m in (
            *REQUIRED_MARKERS,
            *index_markers,
            *grill_markers,
            *bind_markers,
            *focus_markers,
            *usage_markers,
        )
        if " ".join(m.split()) not in flat_text
    ]


@pytest.mark.parametrize("rel_path", COPIES)
def test_adversarial_review_copy_carries_contract(rel_path: str) -> None:
    path = REPO_ROOT / rel_path
    assert path.exists(), f"missing adversarial-review copy: {rel_path}"
    text = path.read_text(encoding="utf-8")
    missing = missing_markers(rel_path, text)
    assert not missing, (
        f"{rel_path} is missing adversarial-review contract markers: {missing}"
    )


@pytest.mark.parametrize("rel_path", COPIES)
def test_adversarial_review_copy_drops_per_round_index(rel_path: str) -> None:
    flat_text = " ".join((REPO_ROOT / rel_path).read_text(encoding="utf-8").split())
    present = [m for m in FORBIDDEN_MARKERS if m in flat_text]
    assert not present, f"{rel_path} still pins rounds to one backend: {present}"


# Flags that opt a review out of backend rotation; the loop's own per-round
# call must carry none of them, in either the CLI or the Pi tool form.
ROTATION_OPT_OUTS = ("--backend", "--model-index", "backend =", "modelIndex =")


@pytest.mark.parametrize("rel_path", COPIES)
def test_loop_review_call_keeps_rotation_on(rel_path: str) -> None:
    text = (REPO_ROOT / rel_path).read_text(encoding="utf-8")
    loop = text.split("\nloop:\n", 1)[1].split('show "Round N critique"', 1)[0]
    call = loop[loop.index("critique = ") :]
    present = [flag for flag in ROTATION_OPT_OUTS if flag in call]
    assert not present, f"{rel_path}'s loop call opts out of rotation: {present}"
