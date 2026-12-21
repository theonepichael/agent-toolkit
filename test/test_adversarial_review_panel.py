#!/usr/bin/env python3
"""Panel-mode tests for adversarial_review.py's ``panel`` subcommand.

stdlib unittest, dependency-free, same conventions as test_adversarial_review.py.
The panel runs each backend call as a child ``_panel-worker`` process; these
tests mock that boundary — ``_spawn_worker`` (which wraps ``subprocess.Popen``)
and ``_collect_children`` (which drains the child pipes) — plus
``llm_backends.eligibility_report``, so no real subprocess ever runs and no
test calls a real backend.
"""

import contextlib
import io
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from contextlib import redirect_stderr
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "agent-scripts"))

import test_bootstrap  # noqa: E402 — HOME must be redirected before production imports
import llm_backends  # noqa: E402
import adversarial_review  # noqa: E402
from pytest_shim import pytest  # noqa: E402

# The real catalogue helper, captured before any class-level patch replaces it —
# the parser tests exercise the production function, not a stub.
_real_available_models = adversarial_review._available_models


class _FakeProc:
    """Hashable stand-in for a spawned Popen child."""

    def __init__(self, returncode: int = 0) -> None:
        self.returncode = returncode

    def poll(self) -> int:
        """A collected child reports done (returncode), never ``None``."""
        return self.returncode


def _eligible_report(mode=None, target_dir=None):
    return {
        b: {"present": True, "eligible": True, "reason": None}
        for b in llm_backends.BACKEND_PRIORITY
    }


# Every model-config env var the preflight reads. A host value leaking in would
# change which models the panel asks for, so each test starts from a clean set.
_MODEL_ENV_VARS = tuple(
    var for pair in adversarial_review._POOL_ENV_VARS.values() for var in pair
)


def _catalogue(*models):
    """A readable catalogue listing exactly ``models``."""
    return adversarial_review._ModelCatalogue(entries=frozenset(models))


def _default_available(backend, *, run_command=None):
    """Pretend ``backend``'s catalogue lists exactly its configured model.

    Keeps the existing panel tests off the new preflight (and off any real
    listing subprocess); a test that cares passes its own fake.
    """
    model = adversarial_review._resolved_model(backend, None)
    return _catalogue(model) if model else adversarial_review._ModelCatalogue()


class _PanelTestCase(unittest.TestCase):
    """Scrub model env vars and stub the catalogue seam for a whole class."""

    def setUp(self) -> None:
        self._saved_env = {
            var: os.environ.pop(var)
            for var in _MODEL_ENV_VARS
            if var in os.environ
        }
        self.addCleanup(self._restore_env)
        catalogue = patch.object(
            adversarial_review, "_available_models", side_effect=_default_available
        )
        catalogue.start()
        self.addCleanup(catalogue.stop)

    def _restore_env(self) -> None:
        for var in _MODEL_ENV_VARS:
            os.environ.pop(var, None)
        os.environ.update(self._saved_env)


def _read_transcript(path: Path) -> str:
    """Return the transcript at ``path``, or ``""`` when the run never wrote it.

    A missing or unreadable transcript must not replace the error the panel
    raised, so this swallows ``OSError`` rather than letting it escape.
    """
    try:
        return path.read_text(encoding="utf-8")
    except OSError:
        return ""


def _run_panel(
    backends,
    *,
    round1=None,
    round1_fail=None,
    round2=None,
    round2_fail=None,
    plan_text="my plan",
    available=None,
    env=None,
    stderr=None,
    spawn_hook=None,
    collect=None,
    transcript_path=None,
    spawned=None,
    spawned_slots=None,
    choose_roster=False,
    eligible=None,
    author_model=None,
    text_only=True,
) -> tuple[str, list[str], str, list[tuple[str, str]]]:
    """Run run_panel with mocked workers.

    ``round1`` maps backend -> round-1 answer text; ``round1_fail`` maps
    backend -> stderr (a round-1 failure). ``round2`` maps backend -> {role:
    text}; ``round2_fail`` maps backend -> {role: stderr}. Returns
    ``(summary, failures, transcript_text, spawned)`` where ``spawned`` is the
    list of ``(backend, prompt)`` in spawn order.

    ``backends`` is the explicit roster (``--backends``), and
    ``choose_roster=True`` instead hands :func:`run_panel` ``None`` so it seats
    one panelist per distinct model family. ``eligible`` replaces the
    all-eligible report, and ``author_model`` is forwarded as the author's own
    model id.

    Three optional seams keep tests that need to observe the run out of the
    temp-dir/patch setup: ``collect`` replaces the canned collect fake (same
    yield shape as ``_collect_children``); ``transcript_path`` writes the
    transcript at a caller-named path instead of a throwaway temp dir; and
    ``spawned``/``spawned_slots`` are caller-owned lists to record spawns into,
    so the log survives a ``PanelError``. On that error path the helper reads
    the transcript before re-raising and attaches it as ``exc.transcript_text``,
    so the transcript is available even when the run aborts.
    """
    round1 = round1 or {}
    round1_fail = round1_fail or {}
    round2 = round2 or {}
    round2_fail = round2_fail or {}
    spawned = [] if spawned is None else spawned
    roster = None if choose_roster else list(backends)

    def fake_spawn(slot, prompt, *, text_only, target_dir, prompt_dir):
        if spawn_hook is not None:
            spawn_hook()
        spawned.append((slot[0], prompt))
        if spawned_slots is not None:
            spawned_slots.append(slot)
        return _FakeProc(0)

    def fake_collect(pending):
        for proc, (slot, role) in list(pending.items()):
            # The canned answers are keyed by backend name: a hand-built
            # multi-slot roster would need its own `collect`.
            backend = slot[0]
            if role == "position":
                if backend in round1_fail:
                    proc.returncode = 1
                    yield proc, (slot, role), "", round1_fail[backend]
                else:
                    yield proc, (slot, role), round1[backend], ""
            else:
                fail = round2_fail.get(backend, {})
                if role in fail:
                    proc.returncode = 1
                    yield proc, (slot, role), "", fail[role]
                else:
                    yield proc, (slot, role), round2[backend][role], ""

    with contextlib.ExitStack() as stack:
        if transcript_path is None:
            directory = stack.enter_context(tempfile.TemporaryDirectory())
            transcript = Path(directory) / "transcript.md"
        else:
            transcript = Path(transcript_path)
        stack.enter_context(patch.dict(os.environ, env or {}))
        stack.enter_context(
            patch.object(
                llm_backends,
                "eligibility_report",
                side_effect=_eligible_report if eligible is None else eligible,
            )
        )
        if available is not None:
            stack.enter_context(
                patch.object(
                    adversarial_review, "_available_models", side_effect=available
                )
            )
        if stderr is not None:
            stack.enter_context(patch.object(sys, "stderr", stderr))
        stack.enter_context(
            patch.object(adversarial_review, "_spawn_worker", side_effect=fake_spawn)
        )
        stack.enter_context(
            patch.object(
                adversarial_review,
                "_collect_children",
                side_effect=fake_collect if collect is None else collect,
            )
        )
        try:
            summary, failures = adversarial_review.run_panel(
                plan_text,
                roster,
                focus_hints=None,
                transcript_path=transcript,
                target_dir=Path.cwd(),
                text_only=text_only,
                author_model=author_model,
            )
        except adversarial_review.PanelError as exc:
            # Tolerant read: a transcript that was never written must not
            # replace the panel's own error with an OSError.
            exc.transcript_text = _read_transcript(transcript)
            raise
        # Success path stays strict, exactly as before: a vanished transcript
        # on a completed run is a bug this helper should not hide.
        text = transcript.read_text(encoding="utf-8")
    return summary, failures, text, spawned


class PanelOrchestrationTests(_PanelTestCase):
    """Round structure, parallel dispatch, anonymisation, failure handling."""

    def test_grounded_panel_seats_only_backends_eligible_for_both_modes(self) -> None:
        """Round 2 runs text-only, so a backend that is grounded-eligible but
        text-only-ineligible (opencode beside its background service) is not seated."""

        def report(mode=None, target_dir=None):
            entries = _eligible_report(mode, target_dir)
            if mode == "text-only":
                entries["opencode"] = {
                    "present": True,
                    "eligible": False,
                    "reason": "a vendor daemon is already listening",
                }
            return entries

        summary, failures, _, spawned = _run_panel(
            backends=("opencode", "codex", "pi"),
            round1={"codex": "c1", "pi": "p1"},
            round2={
                "codex": {"synthesis": "**Agreed** x"},
                "pi": {"cross-examination": "cross p"},
            },
            eligible=report,
            text_only=False,
        )
        self.assertIn("Agreed", summary)
        self.assertNotIn("opencode", {backend for backend, _ in spawned})
        self.assertTrue(
            any("opencode" in f and "daemon" in f for f in failures), failures
        )

    def test_two_rounds_with_summary_and_cross_exam(self) -> None:
        summary, failures, _, spawned = _run_panel(
            backends=("codex", "agy", "pi"),
            round1={"codex": "c1", "agy": "a1", "pi": "p1"},
            round2={
                "codex": {"synthesis": "**Agreed** … **Disputed** … **Open**"},
                "agy": {"cross-examination": "cross a"},
                "pi": {"cross-examination": "cross p"},
            },
        )
        self.assertIn("Agreed", summary)
        self.assertEqual(failures, [])
        round1_spawns = [p for b, p in spawned if "independent reviewers" in p]
        self.assertEqual(len(round1_spawns), 3)
        syn_prompt = next(p for b, p in spawned if "synthesizer of a panel" in p)
        # Per-section counts: the round-1 answers block, then the round-2
        # replies block (n-1 replies, since the synthesizer does not cross-exam).
        round1_section = syn_prompt.split("## Round 2")[0]
        round2_section = syn_prompt.split("## Round 2")[1]
        self.assertEqual(round1_section.count("### Reviewer "), 3)
        self.assertEqual(round2_section.count("### Reviewer "), 2)
        cross_prompts = [
            p for b, p in spawned if "your own round-1 position" in p
        ]
        self.assertEqual(len(cross_prompts), 2)
        for p in cross_prompts:
            self.assertIn("Your round-1 position", p)
            self.assertEqual(p.count("### Reviewer "), 2)

    @pytest.mark.regression(
        "panel-synthesis-omits-round2-concessions",
        "AssertionError: Lists differ: [] != ['ROUND2-CONCEDED-BY-B', "
        "'ROUND2-CONCEDED-BY-C']",
    )
    def test_synthesis_prompt_carries_each_round2_concession(self) -> None:
        """A round-1 dispute fully conceded in round 2 reaches the synthesizer.

        ``ROUND2-CONCEDED-BY-<letter>`` tokens are literals from this test, one
        per cross-examiner, so a fix that forwards only one reply — or
        attributes one to the wrong reviewer — fails here. Round 1 carries the
        dispute the replies resolve (Reviewer B disputed retention, Reviewer C
        disputed the schema).
        """
        _, _, _, spawned = _run_panel(
            backends=("codex", "agy", "pi"),
            round1={
                "codex": "RETENTION-SAFE: keep deletions; schema needs a version",
                "agy": "RETENTION-UNSAFE: drop deletions",
                "pi": "SCHEMA-UNVERSIONED: no version field",
            },
            round2={
                "codex": {"synthesis": "sum"},
                "agy": {
                    "cross-examination": (
                        "ROUND2-CONCEDED-BY-B: RETENTION-SAFE is right, I withdraw"
                    )
                },
                "pi": {
                    "cross-examination": "ROUND2-CONCEDED-BY-C: version field accepted"
                },
            },
        )
        syn_prompt = next(p for b, p in spawned if "synthesizer of a panel" in p)
        tokens = ("ROUND2-CONCEDED-BY-B", "ROUND2-CONCEDED-BY-C")
        # A list-diff assertion keeps the failure message bounded, so the
        # regression marker can carry the observed string verbatim.
        self.assertEqual([t for t in tokens if t in syn_prompt], list(tokens))
        b_heading = syn_prompt.index("### Reviewer B, round 2")
        c_heading = syn_prompt.index("### Reviewer C, round 2")
        self.assertLess(b_heading, syn_prompt.index("ROUND2-CONCEDED-BY-B"))
        self.assertLess(syn_prompt.index("ROUND2-CONCEDED-BY-B"), c_heading)
        self.assertLess(c_heading, syn_prompt.index("ROUND2-CONCEDED-BY-C"))

    def test_synthesis_spawns_only_after_cross_exam_collect_exhausted(self) -> None:
        """Synthesis is dispatched after the last cross-exam reply has landed."""
        # Helper spawn records are ``(backend, prompt)``; the exhaustion marker
        # is a tagged tuple appended by this test's collect fake, so both share
        # one ordered log.
        order: list[tuple] = []

        def collect(pending):
            roles = {role for _proc, (_slot, role) in pending.items()}
            for proc, (slot, role) in list(pending.items()):
                if role == "position":
                    yield proc, (slot, role), "pos", ""
                else:
                    yield proc, (slot, role), "reply", ""
            # Appended after the last yield, so it can only land once every
            # cross-exam reply has been handed back to the panel.
            if "cross-examination" in roles:
                order.append(("collected", "cross-examination", len(pending)))

        _run_panel(
            backends=("codex", "agy", "pi"),
            collect=collect,
            spawned=order,
        )
        # The exhaustion event is recorded only after every cross-exam reply
        # was yielded, so a spawn recorded before it would mean synthesis
        # started while replies were still pending. The batch size is part of
        # the assertion: a sequential (one-at-a-time) collect regression would
        # emit several smaller events, and the last one would be the only real
        # exhaustion.
        self.assertIn(("collected", "cross-examination", 2), order)
        exhaustions = [
            i
            for i, entry in enumerate(order)
            if entry[:2] == ("collected", "cross-examination")
        ]
        self.assertEqual(len(exhaustions), 1)
        synthesis_spawns = [
            i
            for i, entry in enumerate(order)
            if entry[0] != "collected" and "synthesizer of a panel" in entry[1]
        ]
        self.assertEqual(len(synthesis_spawns), 1)
        self.assertGreater(synthesis_spawns[0], exhaustions[0])

    def test_synthesis_replies_render_in_reviewer_order_not_completion_order(
        self,
    ) -> None:
        """Replies are rendered in Reviewer order whatever order they finish in."""
        batches: list[list[str]] = []

        def reverse_collect(pending):
            replies = [
                slot[0]
                for _p, (slot, role) in pending.items()
                if role == "cross-examination"
            ]
            if replies:
                batches.append(replies)
            for proc, (slot, role) in reversed(list(pending.items())):
                if role == "position":
                    text = "position text"
                else:
                    text = "REPLY-FROM-" + ("B" if slot[0] == "agy" else "C")
                yield proc, (slot, role), text, ""

        _, _, _, spawned = _run_panel(
            backends=("codex", "agy", "pi"),
            collect=reverse_collect,
        )
        # Collect yields C, B for the cross-exam batch; the synthesizer's prompt
        # must still present B before C. ``batches`` pins that the whole
        # cross-exam batch really was collected in one call — a one-at-a-time
        # collect would make ``reversed`` a no-op and leave the order untested.
        self.assertEqual(batches, [["agy", "pi"]])
        syn_prompt = next(p for _b, p in spawned if "synthesizer of a panel" in p)
        self.assertLess(
            syn_prompt.index("### Reviewer B, round 2"),
            syn_prompt.index("### Reviewer C, round 2"),
        )
        self.assertLess(
            syn_prompt.index("REPLY-FROM-B"), syn_prompt.index("REPLY-FROM-C")
        )

    @pytest.mark.regression(
        "panel-overflow-counts-only-replies-that-arrived",
        "AssertionError: Lists differ: [] != ['D-REPLY']",
    )
    def test_elision_counts_only_replies_that_arrived(self) -> None:
        """A failed cross-examiner is neither elided nor counted in the total."""
        summary, failures, _, spawned = _run_panel(
            backends=("pi", "codex", "agy", "opencode"),
            round1={
                "pi": "P1",
                "codex": "B-POSITION",
                "agy": "C-POSITION",
                "opencode": "D-POSITION",
            },
            round2={
                "pi": {"synthesis": "summary"},
                "agy": {"cross-examination": "C-REPLY" + "c" * 5000},
                "opencode": {"cross-examination": "D-REPLY" + "d" * 9000},
            },
            round2_fail={"codex": {"cross-examination": "codex boom"}},
        )
        self.assertEqual(summary, "summary")
        syn_prompt = next(p for b, p in spawned if "synthesizer of a panel" in p)
        tokens = ("C-REPLY", "D-REPLY")
        # Reviewer B never produced a reply, so Reviewer C is the one elided and
        # the total counts two replies, not three.
        self.assertEqual([t for t in tokens if t in syn_prompt], ["D-REPLY"])
        self.assertEqual(
            [t for t in ("1 of 2", "1 of 3") if t in syn_prompt], ["1 of 2"]
        )
        self.assertLessEqual(
            len(syn_prompt.encode("utf-8")), adversarial_review._prompt_limit("pi")
        )
        self.assertEqual(len(failures), 2)
        self.assertIn("codex boom", failures[0])
        self.assertIn("Reviewer C", failures[1])
        self.assertNotIn("Reviewer B", failures[1])

    def test_round1_spawns_all_before_collecting(self) -> None:
        order = []

        def fake_spawn(slot, prompt, *, text_only, target_dir, prompt_dir):
            order.append(("spawn", slot[0]))
            return _FakeProc(0)

        def fake_collect(pending):
            order.append(("collect", len(pending)))
            for proc, (slot, role) in list(pending.items()):
                if role == "position":
                    yield proc, (slot, role), "pos", ""
                else:
                    yield proc, (slot, role), "x", ""

        with tempfile.TemporaryDirectory() as d:
            transcript = Path(d) / "t.md"
            with (
                patch.object(
                    llm_backends,
                    "eligibility_report",
                    side_effect=_eligible_report,
                ),
                patch.object(adversarial_review, "_spawn_worker", side_effect=fake_spawn),
                patch.object(
                    adversarial_review, "_collect_children", side_effect=fake_collect
                ),
            ):
                adversarial_review.run_panel(
                    "plan",
                    ["codex", "agy", "pi"],
                    focus_hints=None,
                    transcript_path=transcript,
                    target_dir=Path.cwd(),
                    text_only=True,
                )
        # All three round-1 workers are spawned before the first collect.
        first_collect = order.index(("collect", 3))
        self.assertEqual(order[:first_collect], [
            ("spawn", "codex"),
            ("spawn", "agy"),
            ("spawn", "pi"),
        ])

    def test_anonymisation_redacts_backend_names_in_round2_prompts(self) -> None:
        _, _, _, spawned = _run_panel(
            backends=("codex", "agy"),
            round1={"codex": "mentions codex and agy", "agy": "mentions pi"},
            round2={
                "codex": {"synthesis": "summary"},
                "agy": {"cross-examination": "cross"},
            },
        )
        round2_prompts = [
            p
            for b, p in spawned
            if "synthesizer of a panel" in p or "your own round-1 position" in p
        ]
        self.assertEqual(len(round2_prompts), 2)
        for p in round2_prompts:
            for name in ("codex", "agy", "pi", "opencode", "copilot"):
                self.assertNotRegex(p, rf"\b{name}\b")

    def test_round2_replies_are_redacted_and_still_forwarded(self) -> None:
        """A reply's backend name is redacted while its content is forwarded.

        The positive control (``CONCESSION-TEXT-KEPT``) is what stops this
        passing vacuously against code that never puts the reply in the prompt
        at all.
        """
        _, _, _, spawned = _run_panel(
            backends=("codex", "agy"),
            round1={"codex": "c1", "agy": "a1"},
            round2={
                "codex": {"synthesis": "summary"},
                "agy": {
                    "cross-examination": "CONCESSION-TEXT-KEPT — agy concedes here"
                },
            },
        )
        syn_prompt = next(p for b, p in spawned if "synthesizer of a panel" in p)
        self.assertIn("CONCESSION-TEXT-KEPT", syn_prompt)
        self.assertNotRegex(syn_prompt, r"\bagy\b")

    def test_round1_only_synthesis_overflow_aborts_before_cross_exam(self) -> None:
        """An unfittable round-1-only synthesis prompt spends no round-2 call."""
        # Caller-owned so the log outlives the PanelError the run raises.
        spawned: list[tuple[str, str]] = []

        def collect(pending):
            for proc, (slot, role) in list(pending.items()):
                if role == "position":
                    yield proc, (slot, role), "p" * 15000, ""
                else:
                    yield proc, (slot, role), "reply", ""

        with self.assertRaises(adversarial_review.PanelError) as caught:
            _run_panel(
                backends=("pi", "codex"),
                collect=collect,
                spawned=spawned,
            )
        self.assertEqual(
            caught.exception.outcome, adversarial_review.ReviewOutcome.PAYLOAD_SIZE
        )
        round1_spawns = [p for _b, p in spawned if "independent reviewers" in p]
        self.assertEqual(len(round1_spawns), 2)
        # No round-2 call was made: pi's round-1 answer blows the 14000-byte
        # synthesis budget, and that is knowable before any cross-exam runs.
        self.assertEqual(len(spawned), len(round1_spawns))

    def test_round1_overflow_with_two_positions_still_aborts(self) -> None:
        """Two positions are the floor: an unfittable pair still aborts.

        The pre-existing abort test gives *both* answers 15 KB, so dropping one
        would still overflow — it cannot tell a correct floor from an
        off-by-one ``max_drop``. Here the synthesizer's own answer fits alone,
        so a floor bug would summarise the panel instead of aborting.
        """
        spawned: list[tuple[str, str]] = []
        with self.assertRaises(adversarial_review.PanelError) as caught:
            _run_panel(
                backends=("pi", "codex"),
                round1={"pi": "A-POSITION", "codex": "B-POSITION" + "b" * 15000},
                spawned=spawned,
            )
        # The abort must be the synthesis budget, not some earlier failure.
        message = str(caught.exception)
        self.assertTrue(message.startswith("synthesizer prompt"))
        self.assertTrue(message.endswith("payload limit"))
        round1_spawns = [p for _b, p in spawned if "independent reviewers" in p]
        self.assertEqual(len(round1_spawns), 2)
        self.assertEqual(len(spawned), len(round1_spawns))

    def test_round1_elision_marker_counts_toward_the_limit(self) -> None:
        """A drop level that only fits *without* its marker is not accepted."""
        limit = adversarial_review._prompt_limit("pi")
        brief, _saved = adversarial_review.sanitize_plan_text("my plan")
        c_text = "C-POSITION" + "c" * 7000
        unmarked = adversarial_review._panel_summary_prompt(
            brief,
            adversarial_review._answers_block({"A": "A-POSITION", "C": c_text}),
            n=3,
        )
        # Pad the pinned A position so the surviving pair fits by 50 bytes
        # *without* the round-1 marker, and overflows with it.
        pad = limit - 50 - len(unmarked.encode("utf-8"))
        self.assertGreater(pad, 0)

        spawned: list[tuple[str, str]] = []
        with self.assertRaises(adversarial_review.PanelError) as caught:
            _run_panel(
                backends=("pi", "codex", "agy"),
                round1={
                    "pi": "A-POSITION" + "a" * pad,
                    # Long enough that the *full* three-position prompt overflows,
                    # so a drop is attempted at all.
                    "codex": "B-POSITION" + "b" * 500,
                    "agy": c_text,
                },
                # Stubbed so a pre-marker measurement bug completes the panel
                # instead of dying on a fixture KeyError: the assertion that
                # should fail is "PanelError was not raised".
                round2={
                    "pi": {"synthesis": "summary"},
                    "codex": {"cross-examination": "B-REPLY"},
                    "agy": {"cross-examination": "C-REPLY"},
                },
                spawned=spawned,
            )
        message = str(caught.exception)
        self.assertTrue(message.startswith("synthesizer prompt"))
        self.assertTrue(message.endswith("payload limit"))
        # No synthesis was attempted at a prompt the marker would overflow.
        self.assertEqual(
            [p for _b, p in spawned if "synthesizer of a panel" in p], []
        )

    @pytest.mark.regression(
        "panel-round1-overflow-aborts-before-round2",
        "adversarial_review.PanelError: synthesizer prompt exceeds payload limit",
    )
    def test_oversized_round1_positions_are_elided_with_marker(self) -> None:
        """An oversized round-1-only prompt is elided, not fatal."""
        plan_text = "# Plan\n\nBRIEF-FIRST-LINE\nBRIEF-SECOND-LINE\n"
        summary, failures, _, spawned = _run_panel(
            backends=("pi", "codex", "agy"),
            plan_text=plan_text,
            round1={
                "pi": "ALPHA-POSITION" + "a" * 5000,
                "codex": "BETA-POSITION" + "b" * 5000,
                "agy": "GAMMA-POSITION" + "c" * 5000,
            },
            round2={
                "pi": {"synthesis": "summary"},
                "codex": {"cross-examination": "B-REPLY"},
                "agy": {"cross-examination": "C-REPLY"},
            },
        )
        self.assertEqual(summary, "summary")
        syn_prompt = next(p for b, p in spawned if "synthesizer of a panel" in p)
        # Phase 2 really ran: the cross-examination prompts were spawned and
        # their replies reached the synthesizer, unelected.
        self.assertEqual(
            len([p for _b, p in spawned if "your own round-1 position" in p]), 2
        )
        self.assertIn("B-REPLY", syn_prompt)
        self.assertIn("C-REPLY", syn_prompt)
        self.assertNotIn("Cross-examination replies omitted", syn_prompt)
        # The marked elision: Reviewer B (the lowest non-synthesizer letter) is
        # gone, its marker names it, and A/C's positions survive. Distinct
        # position/reply tokens mean the round-2 marker cannot satisfy this.
        tokens = ("ALPHA-POSITION", "BETA-POSITION", "GAMMA-POSITION")
        self.assertEqual(
            [t for t in tokens if t in syn_prompt],
            ["ALPHA-POSITION", "GAMMA-POSITION"],
        )
        self.assertEqual(
            [
                t
                for t in ("Round-1 positions omitted", "1 of 3", "dropped first (B)")
                if t in syn_prompt
            ],
            ["Round-1 positions omitted", "1 of 3", "dropped first (B)"],
        )
        # The brief is byte-for-byte the sanitized plan text, still sitting in
        # its own template slot.
        brief, _saved = adversarial_review.sanitize_plan_text(plan_text)
        self.assertIn(f"{brief}\n\n## Round 1: independent positions", syn_prompt)
        self.assertLessEqual(
            len(syn_prompt.encode("utf-8")), adversarial_review._prompt_limit("pi")
        )
        self.assertEqual(len(failures), 1)
        # The failure line names the phase, the count, the reviewer, and what
        # the summary was built from — not just "an elision happened".
        self.assertEqual(
            [
                t
                for t in (
                    "round-1 positions",
                    "1 of 3 positions omitted",
                    "Reviewer B",
                    "built from 2 of 3 round-1 positions",
                )
                if t in failures[0]
            ],
            [
                "round-1 positions",
                "1 of 3 positions omitted",
                "Reviewer B",
                "built from 2 of 3 round-1 positions",
            ],
        )

    def test_round1_elision_drops_multiple_positions(self) -> None:
        """A wide panel drops 2+ positions, and the marker names them all."""
        summary, failures, _, spawned = _run_panel(
            backends=("pi", "codex", "agy", "opencode"),
            round1={
                "pi": "ALPHA-POSITION",
                "codex": "BETA-POSITION",
                "agy": "OVERSIZED-POSITION" + "c" * 14000,
                "opencode": "LAST-POSITION",
            },
            round2={"pi": {"synthesis": "summary"}},
            round2_fail={
                "codex": {"cross-examination": "skip"},
                "agy": {"cross-examination": "skip"},
                "opencode": {"cross-examination": "skip"},
            },
        )
        self.assertEqual(summary, "summary")
        syn_prompt = next(p for b, p in spawned if "synthesizer of a panel" in p)
        tokens = (
            "ALPHA-POSITION",
            "BETA-POSITION",
            "OVERSIZED-POSITION",
            "LAST-POSITION",
        )
        self.assertEqual(
            [t for t in tokens if t in syn_prompt],
            ["ALPHA-POSITION", "LAST-POSITION"],
        )
        self.assertIn("2 of 4", syn_prompt)
        self.assertIn("dropped first (B, C)", syn_prompt)
        round1_lines = [f for f in failures if "round-1 positions" in f]
        self.assertEqual(len(round1_lines), 1)
        self.assertIn("2 of 4 positions omitted", round1_lines[0])
        self.assertIn("Reviewer B, Reviewer C", round1_lines[0])
        self.assertLessEqual(
            len(syn_prompt.encode("utf-8")), adversarial_review._prompt_limit("pi")
        )

    def test_round1_elision_pins_synthesizer_not_reviewer_a(self) -> None:
        """When Reviewer A failed round 1, the synthesizer (B) is not elided."""
        summary, _failures, _, spawned = _run_panel(
            backends=("codex", "pi", "agy", "opencode"),
            round1_fail={"codex": "codex boom"},
            round1={
                "pi": "SYNTH-POSITION",
                "agy": "OVERSIZED-POSITION" + "c" * 13000,
                "opencode": "LAST-POSITION",
            },
            round2={
                "pi": {"synthesis": "summary"},
                "agy": {"cross-examination": "C-REPLY"},
                "opencode": {"cross-examination": "D-REPLY"},
            },
        )
        self.assertEqual(summary, "summary")
        syn_prompt = next(p for b, p in spawned if "synthesizer of a panel" in p)
        # Reviewer C is the elided one. A hard-coded "A" pin would evict B
        # (pi, the synthesizer) instead and leave C+D, which does not fit.
        tokens = ("SYNTH-POSITION", "OVERSIZED-POSITION", "LAST-POSITION")
        self.assertEqual(
            [t for t in tokens if t in syn_prompt],
            ["SYNTH-POSITION", "LAST-POSITION"],
        )
        self.assertEqual(
            [t for t in ("1 of 3", "dropped first (C)") if t in syn_prompt],
            ["1 of 3", "dropped first (C)"],
        )

    def test_round1_and_round2_elision_markers_coexist(self) -> None:
        """Both phases can elide the same reviewer, and the markers agree."""
        summary, failures, _, spawned = _run_panel(
            backends=("pi", "codex", "agy"),
            round1={
                "pi": "ALPHA-POSITION" + "a" * 5000,
                "codex": "BETA-POSITION" + "b" * 5000,
                "agy": "GAMMA-POSITION" + "c" * 5000,
            },
            round2={
                "pi": {"synthesis": "summary"},
                "codex": {"cross-examination": "B-REPLY" + "b" * 4000},
                "agy": {"cross-examination": "C-REPLY"},
            },
        )
        self.assertEqual(summary, "summary")
        syn_prompt = next(p for b, p in spawned if "synthesizer of a panel" in p)
        self.assertEqual(
            [
                t
                for t in (
                    "Round-1 positions omitted",
                    "Cross-examination replies omitted",
                )
                if t in syn_prompt
            ],
            ["Round-1 positions omitted", "Cross-examination replies omitted"],
        )
        # Reviewer B lost its position *and* its reply, so the two markers must
        # compose rather than contradict: the round-1 marker only defers to a
        # reply that is present, and both markers route the point to Open.
        self.assertIn("round-2 reply is present below", syn_prompt)
        self.assertIn("Their latest stance is unknown here", syn_prompt)
        self.assertIn("belongs under Open", syn_prompt)
        self.assertEqual(syn_prompt.count("dropped first (B)"), 2)
        # The large B reply went; the small C reply stayed.
        self.assertNotIn("B-REPLY", syn_prompt)
        self.assertIn("C-REPLY", syn_prompt)
        self.assertEqual(len(failures), 2)
        self.assertIn("round-1 positions", failures[0])
        self.assertIn("round-2 replies", failures[1])

    def test_round1_elision_then_round2_marker_does_not_fit(self) -> None:
        """Falling back after round-1 elision reuses the elided prompt."""
        limit = adversarial_review._prompt_limit("pi")

        def panel_with_padding(pad: int, *, replies: bool):
            round2 = {"pi": {"synthesis": "summary"}}
            round2_fail = {}
            if replies:
                round2["codex"] = {
                    "cross-examination": "B-REPLY" + "s" * (limit + 100)
                }
                round2["agy"] = {
                    "cross-examination": "C-REPLY" + "o" * (limit + 100)
                }
            else:
                round2_fail = {
                    "codex": {"cross-examination": "skip"},
                    "agy": {"cross-examination": "skip"},
                }
            return _run_panel(
                backends=("pi", "codex", "agy"),
                round1={
                    # Padding sits on the pinned synthesizer position, so it
                    # survives round-1 elision and tightens the fitted prompt.
                    "pi": "ALPHA-POSITION" + "a" * pad,
                    "codex": "BETA-POSITION" + "b" * 7000,
                    "agy": "GAMMA-POSITION" + "c" * 7000,
                },
                round2=round2,
                round2_fail=round2_fail,
            )

        # Unpadded run with replies: round 1 still elides, and phase 2 drops
        # every reply while the marker still fits — the marked, reply-less
        # prompt after round-1 elision.
        _summary, marked_failures, _, marked_spawned = panel_with_padding(
            0, replies=True
        )
        marked_prompt = next(
            p for b, p in marked_spawned if "synthesizer of a panel" in p
        )
        self.assertEqual(
            [
                t
                for t in (
                    "Round-1 positions omitted",
                    "Cross-examination replies omitted",
                    "2 of 2",
                )
                if t in marked_prompt
            ],
            [
                "Round-1 positions omitted",
                "Cross-examination replies omitted",
                "2 of 2",
            ],
        )
        self.assertNotIn("B-REPLY", marked_prompt)
        self.assertEqual(len(marked_failures), 2)

        # Measuring run: no replies at all, so the prompt is exactly the
        # round-1-only prompt after elision. It must already be elided, or the
        # padded run below could reach the fallback without exercising round 1.
        _summary, measured_failures, _, measured_spawned = panel_with_padding(
            0, replies=False
        )
        measured_prompt = next(
            p for b, p in measured_spawned if "synthesizer of a panel" in p
        )
        self.assertIn("Round-1 positions omitted", measured_prompt)
        self.assertNotIn("BETA-POSITION", measured_prompt)
        self.assertNotIn("## Round 2", measured_prompt)
        self.assertEqual(
            len([f for f in measured_failures if "round-1 positions" in f]), 1
        )
        self.assertEqual([f for f in measured_failures if "round-2 replies" in f], [])
        pad = limit - 50 - len(measured_prompt.encode("utf-8"))
        self.assertGreater(pad, 0)

        summary, failures, _, spawned = panel_with_padding(pad, replies=True)
        self.assertEqual(summary, "summary")
        syn_prompt = next(p for b, p in spawned if "synthesizer of a panel" in p)
        self.assertLessEqual(len(syn_prompt.encode("utf-8")), limit)
        # The fallback is the *elided* round-1-only prompt, not the oversized
        # original and not a marker-carrying prompt.
        self.assertIn("Round-1 positions omitted", syn_prompt)
        self.assertNotIn("Cross-examination replies omitted", syn_prompt)
        self.assertNotIn("## Round 2", syn_prompt)
        self.assertNotIn("BETA-POSITION", syn_prompt)
        self.assertEqual(len(failures), 2)
        self.assertIn("round-1 positions", failures[0])
        self.assertIn("marker did not fit", failures[1])

    def test_round2_elision_notice_keeps_pre_change_wording(self) -> None:
        """The shared notice leaves the round-2 failure line byte-identical."""
        _summary, failures, _, _spawned = _run_panel(
            backends=("pi", "codex", "agy"),
            round1={"pi": "P1", "codex": "B-POSITION", "agy": "C-POSITION"},
            round2={
                "pi": {"synthesis": "summary"},
                "codex": {"cross-examination": "B-REPLY" + "b" * 4000},
                "agy": {"cross-examination": "C-REPLY" + "c" * 9000},
            },
        )
        self.assertEqual(len(failures), 1)
        self.assertEqual(
            failures[0],
            "pi — round 2 (synthesis): prompt exceeds payload limit with "
            "round-2 replies; 1 of 2 replies omitted (Reviewer B); summary "
            "built from 1 of 2 replies plus round-1 positions",
        )

    def test_all_cross_examiners_failing_still_produces_a_summary(self) -> None:
        summary, failures, _, spawned = _run_panel(
            backends=("codex", "agy", "pi"),
            round1={"codex": "c1", "agy": "a1", "pi": "p1"},
            round2={"codex": {"synthesis": "summary"}},
            round2_fail={
                "agy": {"cross-examination": "agy boom"},
                "pi": {"cross-examination": "pi boom"},
            },
        )
        self.assertEqual(summary, "summary")
        syn_prompt = next(p for b, p in spawned if "synthesizer of a panel" in p)
        self.assertIn("c1", syn_prompt)
        self.assertIn("a1", syn_prompt)
        self.assertIn("p1", syn_prompt)
        self.assertNotIn("## Round 2", syn_prompt)
        self.assertIn("round 2 (cross-examination)", failures[0])
        self.assertIn("pi boom", failures[1])

    @pytest.mark.regression(
        "panel-overflow-elides-every-round2-reply",
        "AssertionError: Lists differ: [] != ['1 of 1']",
    )
    def test_oversized_round2_reply_is_elided_with_marker(self) -> None:
        """Overflow elides the reply but states the elision and still summarises."""
        summary, failures, text, spawned = _run_panel(
            backends=("pi", "codex"),
            round1={"pi": "ALPHA-POSITION", "codex": "BETA-POSITION"},
            round2={
                "pi": {"synthesis": "summary"},
                "codex": {
                    "cross-examination": "OVERSIZED-REPLY-MARKER" + "x" * 15000
                },
            },
        )
        self.assertEqual(summary, "summary")
        syn_prompt = next(p for b, p in spawned if "synthesizer of a panel" in p)
        # Both round-1 positions survive; neither the reply marker nor any run
        # of its padding does, and the elision is stated rather than silent.
        self.assertIn("ALPHA-POSITION", syn_prompt)
        self.assertIn("BETA-POSITION", syn_prompt)
        self.assertEqual(
            [
                t
                for t in ("OVERSIZED-REPLY-MARKER", "x" * 200, "1 of 1")
                if t in syn_prompt
            ],
            ["1 of 1"],
        )
        self.assertLessEqual(
            len(syn_prompt.encode("utf-8")),
            adversarial_review._prompt_limit("pi"),
        )
        self.assertEqual(len(failures), 1)
        self.assertIn("round 2 (synthesis)", failures[0])
        self.assertIn("1 of 1", failures[0])
        # The cross-examination really ran and its reply was recorded; only the
        # synthesis prompt elided it.
        cross_spawns = [p for _b, p in spawned if "your own round-1 position" in p]
        self.assertEqual(len(cross_spawns), 1)
        self.assertIn("### Panelist B, round 2", text)
        self.assertIn("OVERSIZED-REPLY-MARKER", text)

    @pytest.mark.regression(
        "panel-overflow-elides-lowest-lettered-reply",
        "AssertionError: Lists differ: [] != ['NEW-REPLY-MARKER']",
    )
    def test_overflow_elides_lowest_lettered_reply_only(self) -> None:
        """Overflow keeps the higher-lettered reply and names the elided one."""
        summary, failures, _, spawned = _run_panel(
            backends=("pi", "codex", "agy"),
            round1={"pi": "P1", "codex": "B-POSITION", "agy": "C-POSITION"},
            round2={
                "pi": {"synthesis": "summary"},
                "codex": {"cross-examination": "OLD-REPLY-MARKER" + "o" * 4000},
                "agy": {"cross-examination": "NEW-REPLY-MARKER" + "n" * 9000},
            },
        )
        self.assertEqual(summary, "summary")
        syn_prompt = next(p for b, p in spawned if "synthesizer of a panel" in p)
        tokens = ("OLD-REPLY-MARKER", "NEW-REPLY-MARKER")
        # Prefix-drop by Reviewer letter, not size: the *larger* reply is kept.
        self.assertEqual(
            [t for t in tokens if t in syn_prompt], ["NEW-REPLY-MARKER"]
        )
        self.assertEqual([t for t in ("1 of 2",) if t in syn_prompt], ["1 of 2"])
        # The marker must name *which* reviewer went, and must stop the
        # synthesizer from reading the omitted round-1 position as current.
        self.assertEqual(
            [
                t
                for t in ("dropped first (B)", "latest stance is unknown")
                if t in syn_prompt
            ],
            ["dropped first (B)", "latest stance is unknown"],
        )
        self.assertLessEqual(
            len(syn_prompt.encode("utf-8")), adversarial_review._prompt_limit("pi")
        )
        self.assertEqual(len(failures), 1)
        self.assertIn("round 2 (synthesis)", failures[0])
        self.assertIn("1 of 2", failures[0])

    @pytest.mark.regression(
        "panel-overflow-drops-reply-when-marker-does-not-fit",
        "AssertionError: Lists differ: [] != ['BIG-REPLY']",
    )
    def test_reply_that_fits_alone_is_dropped_when_the_marker_does_not(
        self,
    ) -> None:
        """The marker's own bytes are counted against the payload limit."""
        limit = adversarial_review._prompt_limit("pi")

        def panel_with_padding(chars: int):
            return _run_panel(
                backends=("pi", "codex", "agy"),
                round1={"pi": "P1", "codex": "B-POSITION", "agy": "C-POSITION"},
                round2={
                    "pi": {"synthesis": "summary"},
                    "codex": {"cross-examination": "SMALL-REPLY" + "s" * 1500},
                    "agy": {"cross-examination": "BIG-REPLY" + "é" * chars},
                },
            )

        # Both runs are sized from a measured prompt, so a template edit moves
        # them with it instead of quietly turning this into a test of nothing.
        # The padding is multibyte, so a character-counting fit check would keep
        # the reply these runs drop: only a UTF-8 byte count decides.
        _summary, known_failures, _, known_spawned = panel_with_padding(5800)
        known_prompt = next(
            p for b, p in known_spawned if "synthesizer of a panel" in p
        )
        self.assertEqual(
            [t for t in ("SMALL-REPLY", "BIG-REPLY") if t in known_prompt],
            ["BIG-REPLY"],
        )
        self.assertIn("1 of 2", known_failures[0])

        # Aim the next run 100 bytes past the limit *with* the marker: the same
        # reply alone is still inside it, so only the marker's bytes drop it.
        chars = 5800 + (limit + 100 - len(known_prompt.encode("utf-8"))) // 2
        self.assertGreater(chars, 1000)
        summary, failures, _, spawned = panel_with_padding(chars)
        self.assertEqual(summary, "summary")
        syn_prompt = next(p for b, p in spawned if "synthesizer of a panel" in p)
        tokens = ("SMALL-REPLY", "BIG-REPLY")
        self.assertEqual([t for t in tokens if t in syn_prompt], [])
        self.assertEqual(
            [t for t in ("2 of 2", "dropped first (B, C)") if t in syn_prompt],
            ["2 of 2", "dropped first (B, C)"],
        )
        self.assertLessEqual(len(syn_prompt.encode("utf-8")), limit)
        self.assertEqual(len(failures), 1)
        self.assertIn("Reviewer B, Reviewer C", failures[0])
        self.assertIn("built from 0 of 2", failures[0])

    @pytest.mark.regression(
        "panel-overflow-notice-names-unsent-marker",
        "AssertionError: Lists differ: [] != ['replies omitted']",
    )
    def test_elision_marker_omitted_when_even_the_marker_does_not_fit(
        self,
    ) -> None:
        """No slack for a marker: fall back, and say the marker went too."""
        limit = adversarial_review._prompt_limit("pi")

        def panel_with_round1_padding(pad: int):
            return _run_panel(
                backends=("pi", "codex", "agy"),
                round1={
                    "pi": "P1",
                    "codex": "B-POSITION" + "p" * pad,
                    "agy": "C-POSITION",
                },
                round2={
                    "pi": {"synthesis": "summary"},
                    # Each reply is past the whole budget on its own, so the
                    # measuring run below lands on the marker-only prompt.
                    "codex": {"cross-examination": "SMALL-REPLY" + "s" * 14000},
                    "agy": {"cross-examination": "OTHER-REPLY" + "o" * 14000},
                },
            )

        # Measure the marker-only prompt with no round-1 padding, then pad until
        # that same prompt lands 100 bytes past the limit: the round-1-only
        # prompt still fits, but nothing carrying the marker does.
        _summary, known_failures, _, known_spawned = panel_with_round1_padding(0)
        known_prompt = next(
            p for b, p in known_spawned if "synthesizer of a panel" in p
        )
        self.assertEqual(
            [t for t in ("replies omitted",) if t in known_prompt],
            ["replies omitted"],
        )
        pad = limit + 100 - len(known_prompt.encode("utf-8"))
        self.assertGreater(pad, 0)

        summary, failures, _, spawned = panel_with_round1_padding(pad)
        self.assertEqual(summary, "summary")
        syn_prompt = next(p for b, p in spawned if "synthesizer of a panel" in p)
        self.assertLessEqual(len(syn_prompt.encode("utf-8")), limit)
        tokens = (
            "Cross-examination replies omitted",
            "SMALL-REPLY",
            "OTHER-REPLY",
        )
        self.assertEqual([t for t in tokens if t in syn_prompt], [])
        self.assertEqual(len(failures), 1)
        self.assertIn("marker did not fit", failures[0])
        self.assertIn("2 of 2", failures[0])

    @pytest.mark.regression(
        "panel-overflow-elides-by-reviewer-letter-not-arrival",
        "AssertionError: Lists differ: [] != ['C-TOKEN', 'D-TOKEN']",
    )
    def test_elision_follows_reviewer_order_not_completion_order(self) -> None:
        """Arrival order neither chooses nor orders what the prompt keeps."""

        def fake_spawn(slot, prompt, *, text_only, target_dir, prompt_dir):
            spawned.append((slot[0], prompt))
            return _FakeProc(0)

        replies = {
            "codex": "B-TOKEN" + "b" * 5000,
            "agy": "C-TOKEN" + "c" * 3000,
            "opencode": "D-TOKEN" + "d" * 7000,
        }

        def reverse_collect(pending):
            for proc, (slot, role) in reversed(list(pending.items())):
                if role == "position":
                    text = "position text"
                elif role == "synthesis":
                    text = "summary"
                else:
                    text = replies[slot[0]]
                yield proc, (slot, role), text, ""

        spawned: list[tuple[str, str]] = []
        with tempfile.TemporaryDirectory() as d:
            transcript = Path(d) / "t.md"
            with (
                patch.object(
                    llm_backends, "eligibility_report", side_effect=_eligible_report
                ),
                patch.object(adversarial_review, "_spawn_worker", side_effect=fake_spawn),
                patch.object(
                    adversarial_review, "_collect_children", side_effect=reverse_collect
                ),
            ):
                adversarial_review.run_panel(
                    "plan",
                    ["pi", "codex", "agy", "opencode"],
                    focus_hints=None,
                    transcript_path=transcript,
                    target_dir=Path.cwd(),
                    text_only=True,
                )
        syn_prompt = next(p for _b, p in spawned if "synthesizer of a panel" in p)
        tokens = ("B-TOKEN", "C-TOKEN", "D-TOKEN")
        # Reviewer B (the lowest letter) is elided even though its reply landed
        # last and is the middle-sized one, so neither a smallest-first nor a
        # largest-first eviction policy would have picked it.
        self.assertEqual([t for t in tokens if t in syn_prompt], ["C-TOKEN", "D-TOKEN"])
        self.assertLess(syn_prompt.index("C-TOKEN"), syn_prompt.index("D-TOKEN"))
        self.assertEqual([t for t in ("1 of 3",) if t in syn_prompt], ["1 of 3"])
        self.assertLessEqual(
            len(syn_prompt.encode("utf-8")), adversarial_review._prompt_limit("pi")
        )

    def test_failed_backend_continues_and_is_recorded(self) -> None:
        summary, failures, text, _ = _run_panel(
            backends=("codex", "agy", "pi"),
            round1={"codex": "c1", "pi": "p1"},
            round1_fail={"agy": "boom"},
            round2={
                "codex": {"synthesis": "summary"},
                "pi": {"cross-examination": "cross"},
            },
        )
        self.assertEqual(summary, "summary")
        self.assertEqual(len(failures), 1)
        self.assertIn("agy — round 1", failures[0])
        self.assertIn("boom", failures[0])
        self.assertIn("boom", text)

    def test_fewer_than_two_successful_round1_is_an_error(self) -> None:
        with self.assertRaises(adversarial_review.PanelError) as caught:
            _run_panel(
                backends=("codex", "agy"),
                round1={"codex": "c1"},
                round1_fail={"agy": "down"},
                round2={"codex": {"synthesis": "summary"}},
            )
        self.assertEqual(
            caught.exception.outcome, adversarial_review.ReviewOutcome.PANEL_FAILED
        )

    def test_synthesis_failure_is_recorded_as_the_final_summary(self) -> None:
        def collect(pending):
            for proc, (slot, role) in list(pending.items()):
                if role == "position":
                    yield proc, (slot, role), "pos", ""
                elif role == "synthesis":
                    proc.returncode = 1
                    yield proc, (slot, role), "", "synthesis boom"
                else:
                    yield proc, (slot, role), "reply", ""

        with tempfile.TemporaryDirectory() as d:
            # A caller-named path proves the transcript_path override: the run
            # appends to the file this test chose, not to a private temp file.
            transcript = Path(d) / "t.md"
            with self.assertRaises(adversarial_review.PanelError) as ctx:
                _run_panel(
                    backends=("codex", "agy"),
                    collect=collect,
                    transcript_path=transcript,
                )
            # The abort path still hands the transcript back, and it is the text
            # this run wrote rather than a stale file's.
            text = ctx.exception.transcript_text
            self.assertEqual(text, transcript.read_text(encoding="utf-8"))
        self.assertEqual(
            ctx.exception.outcome, adversarial_review.ReviewOutcome.PANEL_FAILED
        )
        self.assertIn("### Final summary", text)
        self.assertIn("synthesis boom", text)
        # The synthesizer never cross-examines, so it is never a Panelist entry.
        self.assertNotIn("### Panelist A, round 2", text)

    def test_abort_before_the_transcript_exists_keeps_the_panel_error(self) -> None:
        """A transcript that was never written must not mask the PanelError.

        ``run_panel`` refuses a roster of under two usable backends before it
        opens the transcript, so this abort path genuinely has no file to read:
        the original error must stay the one raised, with an empty transcript
        attached rather than a chained ``OSError``.
        """
        with self.assertRaises(adversarial_review.PanelError) as ctx:
            _run_panel(backends=("codex",))
        self.assertEqual(ctx.exception.transcript_text, "")
        self.assertEqual(
            ctx.exception.outcome, adversarial_review.ReviewOutcome.INVALID_REQUEST
        )

    def test_transcript_records_replies_and_failures(self) -> None:
        _, _, text, _ = _run_panel(
            backends=("codex", "agy", "pi"),
            round1={"codex": "c1", "pi": "p1"},
            round1_fail={"agy": "boom"},
            round2={
                "codex": {"synthesis": "summary"},
                "pi": {"cross-examination": "cross"},
            },
        )
        self.assertIn("Panelists:", text)
        self.assertIn("A = codex", text)
        self.assertIn("## Round 1: independent positions", text)
        self.assertIn("## Round 2: cross-examination", text)
        self.assertIn("### Final summary", text)
        self.assertIn("boom", text)
        self.assertIn("## Failures", text)
        self.assertIn("(tool-written)", text)

    def test_spawn_failure_terminates_already_spawned_children(self) -> None:
        count = {"n": 0}
        running = Mock()
        running.pid = 1234
        running.poll.return_value = None  # still running

        def fake_spawn(slot, prompt, *, text_only, target_dir, prompt_dir):
            if count["n"] >= 1:
                raise OSError("spawn exhausted")
            count["n"] += 1
            return running

        killed = []
        with tempfile.TemporaryDirectory() as d:
            transcript = Path(d) / "t.md"
            with (
                patch.object(
                    llm_backends,
                    "eligibility_report",
                    side_effect=_eligible_report,
                ),
                patch.object(
                    adversarial_review, "_spawn_worker", side_effect=fake_spawn
                ),
                patch.object(adversarial_review.os, "getpgid", side_effect=lambda p: p),
                patch.object(
                    adversarial_review.os,
                    "killpg",
                    side_effect=lambda p, s: killed.append(p),
                ),
            ):
                with self.assertRaises(OSError):
                    adversarial_review.run_panel(
                        "plan",
                        ["codex", "agy", "pi"],
                        focus_hints=None,
                        transcript_path=transcript,
                        target_dir=Path.cwd(),
                        text_only=True,
                    )
        self.assertEqual(killed, [1234])


class CmdPanelValidationTests(_PanelTestCase):
    """Arg parsing / validation: dedup and the fewer-than-2-distinct guard."""

    def _cmd(self, argv):
        parser = adversarial_review.build_parser()
        return parser.parse_args(["panel", *argv])

    def test_duplicate_backends_fail(self) -> None:
        args = self._cmd(["--backends", "codex,codex", "plan.md"])
        with self.assertRaises(SystemExit):
            adversarial_review.cmd_panel(args)

    def test_unknown_backend_fails(self) -> None:
        # --backends is validated at parse time (ArgumentTypeError -> exit 2).
        with self.assertRaises(SystemExit):
            self._cmd(["--backends", "codex,nope", "plan.md"])

    def test_missing_plan_fails(self) -> None:
        args = self._cmd(["--backends", "codex,agy"])
        with self.assertRaises(SystemExit):
            adversarial_review.cmd_panel(args)

    def test_backends_is_optional_for_a_family_roster(self) -> None:
        # No --backends: the roster is chosen by family inside run_panel, so
        # parsing must not demand the flag (that requirement was the whole
        # reason a Copilot-only machine could not run a panel).
        args = self._cmd(["plan.md"])
        self.assertIsNone(args.backends)

    def test_single_backend_still_needs_two(self) -> None:
        args = self._cmd(["--backends", "copilot", "plan.md"])
        stderr = io.StringIO()
        with redirect_stderr(stderr), self.assertRaises(SystemExit):
            adversarial_review.cmd_panel(args)
        # The new guard's own wording, not the old "panel needs at least 2
        # distinct backends (...)" message the parser used to earn from
        # `required=True` plus this check.
        self.assertIn(
            "--backends needs at least 2 distinct backends", stderr.getvalue()
        )


# A pool of three distinct families on one backend: the work machine's shape.
_COPILOT_POOL = ("gpt-5", "gemini-3-pro", "claude-sonnet-4.5")


def _copilot_only(mode=None, target_dir=None):
    """Eligibility with copilot the only installed backend."""
    return {
        backend: {
            "present": backend == "copilot",
            "eligible": backend == "copilot",
            "reason": None if backend == "copilot" else "not installed",
        }
        for backend in llm_backends.BACKEND_PRIORITY
    }


def _copilot_catalogue(pool=_COPILOT_POOL):
    """A catalogue that really lists every entry of ``pool``."""

    def available(backend, *, run_command=None):
        if backend == "copilot":
            return _catalogue(*pool)
        return adversarial_review._ModelCatalogue()

    return available


class FamilyRosterTests(_PanelTestCase):
    """Panelists are (backend, model) slots chosen by model family."""

    @pytest.mark.regression(
        "panel-family-roster-routing-mode-token-refused",
        "AssertionError: PanelError not raised",
    )
    def test_family_roster_refuses_a_routing_mode_author_model(self) -> None:
        """The family-chosen roster refuses a routing mode too."""
        spawned: list[tuple[str, str]] = []
        with self.assertRaises(adversarial_review.PanelError) as caught:
            self._panel(author_model="auto", spawned=spawned)
        self.assertIn("copilot_author_model.py", str(caught.exception))
        self.assertEqual(spawned, [])

    @pytest.mark.regression(
        "panel-routing-mode-refused-before-alias-parsing",
        "AssertionError: 'copilot_author_model.py' not found in "
        '\"ADVERSARIAL_REVIEW_FAMILY_ALIASES entry \'not-an-alias\' is not '
        "'token=family' (lowercase letters on both sides)\"",
    )
    def test_routing_mode_refusal_wins_over_bad_aliases(self) -> None:
        """A malformed alias mapping must not mask the argument error."""
        with self.assertRaises(adversarial_review.PanelError) as caught:
            self._panel(
                author_model="auto",
                env={"ADVERSARIAL_REVIEW_FAMILY_ALIASES": "not-an-alias"},
            )
        self.assertIn("copilot_author_model.py", str(caught.exception))

    def _panel(self, *, author_model=None, env=None, pool=_COPILOT_POOL, **kwargs):
        spawned_slots: list[tuple[str, int | None]] = []
        env_vars = {"ADVERSARIAL_REVIEW_COPILOT_MODEL_POOL": ",".join(pool)}
        env_vars.update(env or {})
        summary, failures, text, spawned = _run_panel(
            backends=(),
            choose_roster=True,
            eligible=_copilot_only,
            available=_copilot_catalogue(pool),
            env=env_vars,
            author_model=author_model,
            spawned_slots=spawned_slots,
            round1={"copilot": "a position"},
            round2={
                "copilot": {
                    "cross-examination": "a cross-examination reply",
                    "synthesis": "the summary",
                }
            },
            **kwargs,
        )
        return summary, failures, text, spawned, spawned_slots

    def test_one_backend_pool_of_three_families_seats_three_panelists(self) -> None:
        summary, failures, text, _spawned, spawned_slots = self._panel()
        self.assertEqual(summary, "the summary")
        self.assertEqual(failures, [])
        # Three round-1 spawns, then two cross-examinations and one synthesis:
        # one panelist per family, all from the same backend's pool.
        self.assertEqual(len(spawned_slots), 6)
        self.assertEqual(
            set(spawned_slots[:3]),
            {("copilot", 0), ("copilot", 1), ("copilot", 2)},
        )
        # Round 2 must dispatch the *other* two panelists, not re-run pool[0]:
        # cross-examination is survivors[1:] and synthesis is survivors[0], so
        # a slot index leaking back to the roster head shows up here.
        self.assertEqual(spawned_slots[3:5], [("copilot", 1), ("copilot", 2)])
        self.assertEqual(spawned_slots[5], ("copilot", 0))
        self.assertIn("A = copilot (gpt-5)", text)
        self.assertIn("B = copilot (gemini-3-pro)", text)
        self.assertIn("C = copilot (claude-sonnet-4.5)", text)

    def test_author_family_is_absent_from_the_roster(self) -> None:
        _summary, _failures, _text, _spawned, spawned_slots = self._panel(
            author_model="claude-sonnet-4.5"
        )
        # The claude slot is dropped, so the two remaining families seat the
        # panel and no dispatch ever targets pool index 2.
        self.assertEqual(set(spawned_slots), {("copilot", 0), ("copilot", 1)})

    def test_a_pool_entry_listed_twice_seats_one_panelist(self) -> None:
        # Neither id resolves to a family, so each is its own family — but the
        # *same* model twice is one model, never two seats of it.
        with self.assertRaises(adversarial_review.PanelError) as caught:
            self._panel(pool=("123-model", "123-model"))
        self.assertIn("found: copilot (no family)", str(caught.exception))

    def test_two_distinct_opaque_ids_still_seat_two_panelists(self) -> None:
        summary, failures, _text, _spawned, spawned_slots = self._panel(
            pool=("123-model", "456-model")
        )
        self.assertEqual(summary, "the summary")
        self.assertEqual(failures, [])
        self.assertEqual(set(spawned_slots[:2]), {("copilot", 0), ("copilot", 1)})

    def test_fewer_than_two_families_names_the_families_found(self) -> None:
        # Two models, one family (`o3` aliased to gpt): no panel is possible.
        with self.assertRaises(adversarial_review.PanelError) as caught:
            self._panel(
                pool=("gpt-5", "o3"),
                env={"ADVERSARIAL_REVIEW_FAMILY_ALIASES": "o=gpt"},
            )
        message = str(caught.exception)
        self.assertIn("2 distinct model families", message)
        self.assertIn("found: gpt (copilot)", message)
        self.assertNotIn("gemini", message)
        self.assertEqual(
            caught.exception.outcome, adversarial_review.ReviewOutcome.CONFIG_ERROR
        )

    def test_author_exclusion_can_leave_too_few_families(self) -> None:
        with self.assertRaises(adversarial_review.PanelError) as caught:
            self._panel(
                pool=("claude-sonnet-4.5", "gpt-5"),
                author_model="claude-sonnet-4.5",
            )
        message = str(caught.exception)
        self.assertIn("after excluding the author's family 'claude'", message)
        self.assertIn("found: gpt (copilot)", message)
        self.assertEqual(
            caught.exception.outcome, adversarial_review.ReviewOutcome.AUTHOR_FAMILY
        )


class ExplicitRosterExclusionTests(_PanelTestCase):
    """--author-model means the same thing on a named roster as in `review`."""

    def test_named_backend_of_the_author_family_is_dropped(self) -> None:
        spawned_slots: list[tuple[str, int | None]] = []
        summary, failures, _text, spawned = _run_panel(
            backends=("codex", "copilot", "agy"),
            author_model="gpt-5",
            env={"ADVERSARIAL_REVIEW_CODEX_MODEL": "gpt-5"},
            spawned_slots=spawned_slots,
            round1={"copilot": "c", "agy": "a"},
            round2={
                "copilot": {"synthesis": "the summary", "cross-examination": "x"},
                "agy": {"cross-examination": "y"},
            },
        )
        self.assertEqual(summary, "the summary")
        self.assertEqual(failures, [])
        # codex's only configured model is the author's family, so it never
        # dispatches; the roster is still one panelist per named backend.
        self.assertNotIn("codex", [backend for backend, _ in spawned])
        self.assertEqual(
            set(spawned_slots[:2]), {("copilot", None), ("agy", None)}
        )

    def test_exclusion_can_leave_a_named_roster_too_small(self) -> None:
        with self.assertRaises(adversarial_review.PanelError) as caught:
            _run_panel(
                backends=("codex", "agy"),
                author_model="gpt-5",
                env={"ADVERSARIAL_REVIEW_CODEX_MODEL": "gpt-5"},
            )
        message = str(caught.exception)
        self.assertIn("panel needs at least 2 panelists", message)
        self.assertIn("--author-model excluded codex", message)
        self.assertIn("family 'gpt'", message)
        self.assertEqual(
            caught.exception.outcome, adversarial_review.ReviewOutcome.AUTHOR_FAMILY
        )

    def test_named_slot_pins_past_an_excluded_pool_entry(self) -> None:
        spawned_slots: list[tuple[str, int | None]] = []
        _summary, failures, _text, _spawned = _run_panel(
            backends=("copilot", "agy"),
            author_model="gpt-5",
            env={"ADVERSARIAL_REVIEW_COPILOT_MODEL_POOL": "gpt-5,gemini-3-pro"},
            available=_copilot_catalogue(("gpt-5", "gemini-3-pro")),
            spawned_slots=spawned_slots,
            round1={"copilot": "c", "agy": "a"},
            round2={
                "copilot": {"synthesis": "the summary", "cross-examination": "x"},
                "agy": {"cross-examination": "y"},
            },
        )
        self.assertEqual(failures, [])
        # Unpinned would resolve pool[0] — the very family just excluded — so
        # the slot pins the first kept entry instead.
        self.assertEqual(spawned_slots[0], ("copilot", 1))

    @pytest.mark.regression(
        "panel-author-model-routing-mode-token-refused",
        "AssertionError: PanelError not raised",
    )
    def test_panel_refuses_a_routing_mode_author_model(self) -> None:
        """`auto` is a routing mode: no panelist is seated against it.

        Canned round answers are supplied so the pre-fix run *completes* (a
        panel that seated a roster) rather than dying in the fake collector —
        the failure this test must show is the missing refusal. The recorder on
        ``eligibility_report`` proves the guard is a static argument check, not
        something discovered after probing the machine.
        """
        probed: list[object] = []

        def recording_eligible(mode=None, target_dir=None):
            probed.append((mode, target_dir))
            return _eligible_report(mode, target_dir)

        spawned: list[tuple[str, str]] = []
        with self.assertRaises(adversarial_review.PanelError) as caught:
            _run_panel(
                backends=("pi", "codex"),
                author_model="auto",
                eligible=recording_eligible,
                spawned=spawned,
                round1={"pi": "A-POSITION", "codex": "B-POSITION"},
                round2={
                    "pi": {"synthesis": "the summary"},
                    "codex": {"cross-examination": "B-REPLY"},
                },
            )
        # Wording is the point: the error must name the lookup script an agent
        # acts on, not just call the value invalid.
        self.assertIn("copilot_author_model.py", str(caught.exception))
        self.assertEqual(
            caught.exception.outcome, adversarial_review.ReviewOutcome.INVALID_REQUEST
        )
        self.assertEqual(spawned, [])
        self.assertEqual(probed, [])


class PanelSlotDispatchTests(_PanelTestCase):
    """A slot's pool index reaches the child process, an unpinned one never does."""

    def _spawn_argv(self, slot) -> list[str]:
        recorded: list[list[str]] = []

        def fake_popen(cmd, **kwargs):
            recorded.append(list(cmd))
            return Mock()

        with (
            tempfile.TemporaryDirectory() as d,
            patch.object(adversarial_review.subprocess, "Popen", side_effect=fake_popen),
        ):
            adversarial_review._spawn_worker(
                slot,
                "a prompt",
                text_only=True,
                target_dir=Path(d),
                prompt_dir=Path(d),
            )
        return recorded[0]

    def test_pinned_slot_passes_its_model_index(self) -> None:
        argv = self._spawn_argv(("copilot", 2))
        self.assertIn("--model-index", argv)
        self.assertEqual(argv[argv.index("--model-index") + 1], "2")

    def test_unpinned_slot_omits_the_flag(self) -> None:
        self.assertNotIn("--model-index", self._spawn_argv(("copilot", None)))

    def test_panel_worker_dispatches_the_pinned_index(self) -> None:
        parser = adversarial_review.build_parser()
        args = parser.parse_args(
            [
                "panel-worker",
                "--backend",
                "copilot",
                "--prompt-file",
                "ignored.md",
                "--model-index",
                "1",
            ]
        )
        with (
            patch.object(
                adversarial_review.Path, "read_text", return_value="a prompt"
            ),
            patch.object(
                adversarial_review, "_run_backend_once", return_value="an answer"
            ) as once,
            patch.object(sys, "stdout", io.StringIO()),
        ):
            adversarial_review.cmd_panel_worker(args)
        self.assertEqual(once.call_args.kwargs["model_index"], 1)


@contextlib.contextmanager
def _grill_artifact(name: str, content: str):
    """Write a file under the sandbox grill root; remove it afterwards."""
    grill = Path(adversarial_review._data_dir())
    grill.mkdir(parents=True, exist_ok=True)
    path = grill / name
    path.write_text(content, encoding="utf-8")
    try:
        yield path
    finally:
        path.unlink(missing_ok=True)


def _completed(cmd, returncode=0, stdout=""):
    import subprocess

    return subprocess.CompletedProcess(cmd, returncode, stdout=stdout, stderr="")


def _listing_by_binary(listings):
    """A ``subprocess.run`` stand-in serving a listing per backend binary.

    The real ``_available_models`` looks the argv up itself, so this is the
    subprocess boundary a test patches: ``listings`` maps the binary name
    (``agy``/``pi``/``opencode``) to what that listing command prints.
    """

    def run(cmd, **kwargs):
        return _completed(cmd, stdout=listings.get(cmd[0], ""))

    return run


def _pi_pinned_provider() -> str:
    """The provider the pi runner pins, as the catalogue parser reads it."""
    return str(llm_backends.BACKEND_ISOLATION.get("pi", {}).get("_provider") or "")


class PreflightModelTests(_PanelTestCase):
    """The configured-model preflight: catalogue check, never a live probe."""

    def _write_pi_registry(self, models: list[dict[str, object]]) -> None:
        settings = Path.home() / ".pi" / "agent" / "settings.json"
        settings.parent.mkdir(parents=True, exist_ok=True)
        settings.write_text(
            json.dumps({"defaultProvider": "opencode-go"}),
            encoding="utf-8",
        )
        registry = Path.home() / ".pi" / "agent" / "models-store.json"
        registry.parent.mkdir(parents=True, exist_ok=True)
        registry.write_text(
            json.dumps(
                {
                    "opencode-go": {
                        "models": models,
                        "lastModified": 1,
                    }
                }
            ),
            encoding="utf-8",
        )

    @pytest.mark.regression(
        "model-catalogue-unreadable-is-reported-not-skipped",
        "AssertionError: Items in the second set but not the first:",
    )
    def test_unreadable_catalogue_is_a_reported_failure_not_a_notice(self) -> None:
        """A listing this parser cannot read rejects the slot, visibly.

        Each backend's command runs, exits 0, and prints something in a shape
        the parser no longer recognises. That must land in ``rejected`` (a
        round-1 failure naming the catalogue); pre-fix it is indistinguishable
        from a backend that publishes no listing at all, so the slot survives
        unverified.
        """
        self._write_pi_registry([])
        listings = {
            # agy without its id<TAB>display-name shape.
            "agy": "gemini-4-neon-high  Gemini 4 Neon (High)\n",
            # pi with a table, but no row for the provider the runner pins.
            "pi": "provider     model    context\nother  x-model  1M\n",
            # opencode printing prose instead of provider/model ids.
            "opencode": "Fetching available models...\n",
        }
        slots = [("agy", None), ("pi", None), ("opencode", None)]
        labels = {slot: f"{slot[0].upper()} = {slot[0]}" for slot in slots}
        stderr = io.StringIO()
        with (
            patch.dict(
                os.environ,
                {
                    "ADVERSARIAL_REVIEW_AGY_MODEL": "gemini-3.1-pro-high",
                    "ADVERSARIAL_REVIEW_PI_MODEL": "glm-5.2",
                    "ADVERSARIAL_REVIEW_OPENCODE_MODEL": "opencode/beam-free",
                },
            ),
            patch.object(
                adversarial_review, "_available_models", _real_available_models
            ),
            patch.object(
                adversarial_review.subprocess,
                "run",
                side_effect=_listing_by_binary(listings),
            ),
            patch.object(sys, "stderr", stderr),
        ):
            rejected = adversarial_review._preflight_model_failures(slots, labels)
        self.assertEqual({slot for slot, _reason in rejected}, set(slots))
        for slot, reason in rejected:
            self.assertIn(slot[0], reason)
            self.assertIn("catalogue", reason)
        printed = stderr.getvalue()
        for slot, _reason in rejected:
            self.assertIn(labels[slot], printed)

    @pytest.mark.regression(
        "panel-drops-unreadable-catalogue-panelist",
        "AssertionError: Items in the first set but not the second:",
    )
    def test_panel_drops_unreadable_catalogue_panelist_and_keeps_rest(self) -> None:
        """One unreadable listing costs that panelist, not the panel."""
        self._write_pi_registry(
            [
                {
                    "id": "glm-5.2",
                    "provider": "opencode-go",
                    "type": "chat",
                }
            ]
        )
        listings = {
            "agy": "gemini-4-neon-high  Gemini 4 Neon (High)\n",
            "pi": (
                "provider     model    context\n"
                f"{_pi_pinned_provider()}  glm-5.2  200K\n"
            ),
            "opencode": "opencode/beam-free\n",
        }
        stderr = io.StringIO()
        at_first_spawn: list[str] = []

        def hook() -> None:
            if not at_first_spawn:
                at_first_spawn.append(stderr.getvalue())

        with patch.object(
            adversarial_review.subprocess,
            "run",
            side_effect=_listing_by_binary(listings),
        ):
            summary, failures, _text, spawned = _run_panel(
                backends=("agy", "pi", "opencode"),
                # Every panelist can answer, so pre-fix (agy still spawns) the
                # run completes instead of failing in the collect fixture.
                round1={"agy": "a1", "pi": "p1", "opencode": "o1"},
                round2={
                    "agy": {
                        "synthesis": "agy-synthesis",
                        "cross-examination": "agy-cross",
                    },
                    "opencode": {
                        "synthesis": "oc-synthesis",
                        "cross-examination": "cross",
                    },
                    "pi": {
                        "synthesis": "summary",
                        "cross-examination": "pi-cross",
                    },
                },
                available=_real_available_models,
                env={
                    "ADVERSARIAL_REVIEW_AGY_MODEL": "gemini-3.1-pro-high",
                    "ADVERSARIAL_REVIEW_PI_MODEL": "glm-5.2",
                    "ADVERSARIAL_REVIEW_OPENCODE_MODEL": "opencode/beam-free",
                },
                stderr=stderr,
                spawn_hook=hook,
            )
        self.assertEqual(
            {backend for backend, _ in spawned}, {"opencode", "pi"}
        )
        self.assertEqual(len(failures), 1)
        self.assertIn("agy", failures[0])
        self.assertIn("catalogue", failures[0])
        # The finding is established before anything spawns, in the same shape
        # the returned failure line uses.
        self.assertIn("round 1 (position)", at_first_spawn[0])
        self.assertIn(failures[0], at_first_spawn[0])
        self.assertEqual(summary, "summary")

    def test_failed_listing_command_is_a_notice_not_a_rejection(self) -> None:
        """A flaky listing command must not cost a healthy panelist its seat.

        ``agy models`` fetches over the network, so an exit code, a timeout or
        a missing binary is transient: the model cannot be verified, but the
        slot is not rejected and the panelist still runs.
        """
        slot = ("agy", None)
        labels = {slot: "A = agy"}
        stderr = io.StringIO()
        with (
            patch.dict(os.environ, {"ADVERSARIAL_REVIEW_AGY_MODEL": "gemini-4-neon"}),
            patch.object(
                adversarial_review,
                "_available_models",
                lambda backend, run_command=None: adversarial_review._ModelCatalogue(
                    detail="the listing command exited 7"
                ),
            ),
            patch.object(sys, "stderr", stderr),
        ):
            rejected = adversarial_review._preflight_model_failures([slot], labels)
        self.assertEqual(rejected, [])
        printed = stderr.getvalue()
        self.assertIn("cannot be verified", printed)
        self.assertIn("exited 7", printed)

    def test_both_no_catalogue_backends_stay_unverifiable_and_run(self) -> None:
        """Control: codex and copilot are noticed, never rejected, still spawn.

        Both backends publish no listing command at all, which is the steady
        state the preflight must keep treating differently from a listing it
        could not read. Goes through the real ``_available_models`` (which
        runs no subprocess for these two), with a configured model on each so
        the preflight actually reaches its notice branch.
        """
        stderr = io.StringIO()
        _summary, failures, _text, spawned = _run_panel(
            backends=("codex", "copilot"),
            round1={"codex": "c1", "copilot": "g1"},
            round2={
                "codex": {"synthesis": "summary", "cross-examination": "x"},
                "copilot": {"cross-examination": "cross", "synthesis": "s"},
            },
            available=_real_available_models,
            env={
                "ADVERSARIAL_REVIEW_CODEX_MODEL": "o9-stale",
                "ADVERSARIAL_REVIEW_COPILOT_MODEL": "gpt-5-fake",
            },
            stderr=stderr,
        )
        self.assertEqual(failures, [])
        self.assertEqual({backend for backend, _ in spawned}, {"codex", "copilot"})
        unverifiable = [
            line
            for line in stderr.getvalue().splitlines()
            if "cannot be verified" in line
        ]
        self.assertEqual(len(unverifiable), 2)
        self.assertTrue(any("o9-stale" in line for line in unverifiable))
        self.assertTrue(any("gpt-5-fake" in line for line in unverifiable))

    def test_stale_configured_model_is_reported_before_round1(self) -> None:
        stderr = io.StringIO()
        at_first_spawn: list[str] = []

        def available(backend, *, run_command=None):
            if backend == "agy":
                return _catalogue("gemini-4-neon-high", "Gemini 4 Neon (High)")
            return adversarial_review._ModelCatalogue()

        def hook() -> None:
            if not at_first_spawn:
                at_first_spawn.append(stderr.getvalue())

        summary, failures, text, spawned = _run_panel(
            backends=("codex", "agy", "pi"),
            round1={"codex": "c1", "pi": "p1"},
            round2={
                "codex": {"synthesis": "summary"},
                "pi": {"cross-examination": "cross"},
            },
            available=available,
            env={"ADVERSARIAL_REVIEW_AGY_MODEL": "gemini-3.1-pro-high"},
            stderr=stderr,
            spawn_hook=hook,
        )
        self.assertEqual(summary, "summary")
        self.assertEqual(len(failures), 1)
        line = failures[0]
        self.assertIn("agy", line)
        self.assertIn("gemini-3.1-pro-high", line)
        self.assertIn("ADVERSARIAL_REVIEW_AGY_MODEL", line)
        self.assertIn("not in agy", line)
        self.assertNotIn("agy", [b for b, _ in spawned])
        # Printed before the first round-1 spawn, not only at the end, and in
        # the same shape the returned failure lines use.
        self.assertIn("gemini-3.1-pro-high", at_first_spawn[0])
        self.assertIn("round 1 (position)", at_first_spawn[0])
        self.assertIn("[failed]", text)

    def test_opencode_listing_does_not_start_the_background_service(self) -> None:
        seen = []

        def run(cmd, **kwargs):
            seen.append(cmd)
            return _completed(cmd, stdout="opencode-go/hy4\n")

        catalogue = _real_available_models("opencode", run_command=run)
        self.assertEqual(seen, [["opencode", "models", "--standalone"]])
        self.assertEqual(catalogue.entries, frozenset({"opencode-go/hy4"}))

    def test_model_listing_parses_each_backend_cli(self) -> None:
        agy_out = (
            "Fetching available models...\n"
            "gemini-4-neon-high\tGemini 4 Neon (High)\n"
        )
        catalogue = _real_available_models(
            "agy", run_command=lambda *a, **k: _completed(a[0], stdout=agy_out)
        )
        self.assertTrue(catalogue.publishes)
        self.assertEqual(catalogue.detail, "")
        self.assertEqual(
            catalogue.entries,
            frozenset({"gemini-4-neon-high", "Gemini 4 Neon (High)"}),
        )

        self._write_pi_registry(
            [
                {
                    "id": "glm-5.2",
                    "provider": "opencode-go",
                    "type": "chat",
                }
            ]
        )
        catalogue = _real_available_models("pi")
        self.assertEqual(
            catalogue.entries, frozenset({"opencode-go/glm-5.2", "glm-5.2"})
        )

        oc_out = "opencode/beam-free\nopencode/big-pickle\n"
        catalogue = _real_available_models(
            "opencode", run_command=lambda *a, **k: _completed(a[0], stdout=oc_out)
        )
        self.assertEqual(
            catalogue.entries,
            frozenset({"opencode/beam-free", "opencode/big-pickle"}),
        )

        # A backend with no listing command is the steady "publishes no
        # catalogue" case: no entries, no reason, and no subprocess at all.
        for backend in ("codex", "copilot"):
            called = Mock()
            unpublished = _real_available_models(backend, run_command=called)
            self.assertFalse(unpublished.publishes)
            self.assertEqual(unpublished.entries, frozenset())
            self.assertEqual(unpublished.detail, "")
            called.assert_not_called()

        # A command that could not produce a listing is a transient failure,
        # not an unrecognised format: the preflight notes it and the panelist
        # still runs.
        failed = _real_available_models(
            "agy", run_command=lambda *a, **k: _completed(a[0], returncode=1)
        )
        self.assertTrue(failed.publishes)
        self.assertFalse(failed.unrecognised)
        self.assertEqual(failed.entries, frozenset())
        self.assertIn("exited 1", failed.detail)

        # Output arrived and nothing parsed: this is the anomaly.
        fetching_only = _real_available_models(
            "agy",
            run_command=lambda *a, **k: _completed(
                a[0], stdout="Fetching available models...\n"
            ),
        )
        self.assertTrue(fetching_only.publishes)
        self.assertTrue(fetching_only.unrecognised)
        self.assertEqual(fetching_only.entries, frozenset())
        self.assertNotEqual(fetching_only.detail, "")

        # Status text is not a catalogue: reading it as models would flag a
        # perfectly good configured model as stale. It is also not silence —
        # the reason is reported so a format change cannot pass for "nothing
        # to check".
        (Path.home() / ".pi" / "agent" / "models-store.json").unlink(
            missing_ok=True
        )
        status_pi = _real_available_models(
            "pi",
            run_command=lambda *a, **k: _completed(
                a[0], stdout="No models are available for this account\n"
            ),
        )
        self.assertTrue(status_pi.publishes)
        self.assertTrue(status_pi.unrecognised)
        self.assertEqual(status_pi.entries, frozenset())
        self.assertNotEqual(status_pi.detail, "")
        status_opencode = _real_available_models(
            "opencode",
            run_command=lambda *a, **k: _completed(
                a[0], stdout="No models available\n"
            ),
        )
        self.assertTrue(status_opencode.publishes)
        self.assertTrue(status_opencode.unrecognised)
        self.assertEqual(status_opencode.entries, frozenset())
        self.assertNotEqual(status_opencode.detail, "")

        def timed_out(*args, **kwargs):
            import subprocess

            raise subprocess.TimeoutExpired(cmd=args[0], timeout=60)

        timed_out_catalogue = _real_available_models("agy", run_command=timed_out)
        self.assertTrue(timed_out_catalogue.publishes)
        self.assertFalse(timed_out_catalogue.unrecognised)
        self.assertEqual(timed_out_catalogue.entries, frozenset())
        self.assertIn("timed out", timed_out_catalogue.detail)

        blank = _real_available_models(
            "opencode", run_command=lambda *a, **k: _completed(a[0], stdout="\n")
        )
        self.assertTrue(blank.publishes)
        self.assertFalse(blank.unrecognised)
        self.assertEqual(blank.entries, frozenset())
        self.assertIn("printed nothing", blank.detail)

        # A listing binary that is gone must not abort the preflight, nor read
        # as "publishes no catalogue".
        def missing_binary(*args, **kwargs):
            raise FileNotFoundError(2, "No such file or directory", "agy")

        missing = _real_available_models("agy", run_command=missing_binary)
        self.assertTrue(missing.publishes)
        self.assertFalse(missing.unrecognised)
        self.assertEqual(missing.entries, frozenset())
        self.assertNotEqual(missing.detail, "")

    def test_unreadable_listing_names_the_empty_case(self) -> None:
        """The reason distinguishes a changed table from an absent pinned row."""
        self._write_pi_registry([])
        # A row in another provider: the table is readable, the pinned
        # provider simply has no row.
        pinned = _pi_pinned_provider()
        absent_provider = _real_available_models(
            "pi",
            run_command=lambda *a, **k: _completed(
                a[0],
                stdout="provider  model  context\nsome-other  x-model  1M\n",
            ),
        )
        self.assertEqual(absent_provider.entries, frozenset())
        self.assertTrue(absent_provider.unrecognised)
        self.assertIn(pinned, absent_provider.detail)

        # No row in the table's shape at all: a format change.
        changed_pi = _real_available_models(
            "pi",
            run_command=lambda *a, **k: _completed(
                a[0],
                stdout="provider  model  context\nopencode-go  glm-5.2\n",
            ),
        )
        self.assertEqual(changed_pi.entries, frozenset())
        self.assertTrue(changed_pi.unrecognised)
        self.assertIn("no chat models", changed_pi.detail)

        # Review dispatch pins opencode-go independently of launch settings.
        self._write_pi_registry([])
        unpinned = _real_available_models("pi")
        self.assertEqual(unpinned.entries, frozenset())
        self.assertTrue(unpinned.unrecognised)
        self.assertIn("no chat models", unpinned.detail)

    def test_model_catalogue_refuses_entries_and_reason_together(self) -> None:
        with self.assertRaises(ValueError):
            adversarial_review._ModelCatalogue(
                entries=frozenset({"m"}), detail="why"
            )
        unpublished = adversarial_review._ModelCatalogue()
        self.assertFalse(unpublished.publishes)
        self.assertTrue(
            adversarial_review._ModelCatalogue(entries=frozenset({"m"})).publishes
        )
        self.assertTrue(adversarial_review._ModelCatalogue(detail="why").publishes)

        # An unrecognised listing has to say what it expected, so the report
        # can name the shape that changed.
        with self.assertRaises(ValueError):
            adversarial_review._ModelCatalogue(unrecognised=True)

        # A listing command added without a parser branch must raise rather
        # than report a format mismatch it never inspected.
        with self.assertRaises(ValueError):
            adversarial_review._parse_model_catalogue("newbackend", "m  Model\n")

    def test_model_in_catalogue_normalizes_case_and_thinking_suffix(self) -> None:
        self.assertTrue(
            adversarial_review._model_in_catalogue(
                "opencode-go/mimo-v2.6-pro:high",
                {"opencode-go/mimo-v2.6-pro"},
                thinking_suffix=True,
            )
        )
        # Only pi honours a thinking suffix; another backend's CLI would reject
        # the suffixed id instead of ignoring the suffix.
        self.assertFalse(
            adversarial_review._model_in_catalogue(
                "opencode/beam-free:high", {"opencode/beam-free"}
            )
        )
        self.assertTrue(
            adversarial_review._model_in_catalogue(
                "Gemini 3.8 Flash (High)",
                {"gemini-3.8-flash-high", "Gemini 3.8 Flash (High)"},
            )
        )
        # No punctuation normalization: an id form is its own catalogue entry.
        self.assertFalse(
            adversarial_review._model_in_catalogue(
                "Gemini 3.8 Flash (High)", {"gemini-3.8-flash-high"}
            )
        )
        self.assertFalse(
            adversarial_review._model_in_catalogue(
                "gemini-3.1-pro-high", {"gemini-4-neon-high"}
            )
        )
        self.assertFalse(
            adversarial_review._model_in_catalogue("beam-free", {"opencode/beam-free"})
        )

    def test_no_catalogue_reports_unverifiable_and_makes_no_probe_call(self) -> None:
        stderr = io.StringIO()
        with patch.object(adversarial_review, "_probe_one_model") as probe:
            _, failures, _, spawned = _run_panel(
                backends=("codex", "agy"),
                round1={"codex": "c1", "agy": "a1"},
                round2={
                    "codex": {"synthesis": "summary"},
                    "agy": {"cross-examination": "cross"},
                },
                available=lambda backend, run_command=None: (
                    adversarial_review._ModelCatalogue()
                ),
                env={"ADVERSARIAL_REVIEW_CODEX_MODEL": "o9-stale"},
                stderr=stderr,
            )
        self.assertEqual(failures, [])
        self.assertIn("o9-stale", stderr.getvalue())
        self.assertIn("codex", [b for b, _ in spawned])
        probe.assert_not_called()

    def test_two_selected_one_stale_keeps_roster_and_skips_doomed_spawn(self) -> None:
        spawned: list[tuple[str, str]] = []
        with tempfile.TemporaryDirectory() as d:
            transcript = Path(d) / "t.md"
            with (
                patch.object(
                    llm_backends, "eligibility_report", side_effect=_eligible_report
                ),
                patch.object(
                    adversarial_review,
                    "_available_models",
                    side_effect=lambda backend, run_command=None: (
                        _catalogue("gemini-4-neon-high")
                        if backend == "agy"
                        else adversarial_review._ModelCatalogue()
                    ),
                ),
                patch.dict(
                    os.environ, {"ADVERSARIAL_REVIEW_AGY_MODEL": "gemini-3.1-pro-high"}
                ),
                patch.object(
                    adversarial_review,
                    "_spawn_worker",
                    side_effect=lambda backend, prompt, **kw: spawned.append(
                        (backend, prompt)
                    ),
                ),
                patch.object(
                    adversarial_review, "_collect_children", side_effect=lambda p: iter(())
                ),
            ):
                with self.assertRaises(adversarial_review.PanelError):
                    adversarial_review.run_panel(
                        "plan",
                        ["codex", "agy"],
                        focus_hints=None,
                        transcript_path=transcript,
                        target_dir=Path.cwd(),
                        text_only=True,
                    )
            text = transcript.read_text(encoding="utf-8")
        self.assertIn("A = codex", text)
        self.assertIn("B = agy", text)
        self.assertIn("[failed]", text)
        self.assertEqual(spawned, [])


class InliningTests(_PanelTestCase):
    """Grill-artifact inlining: round 1 only, budgeted, and contained."""

    def test_brief_referencing_grill_artifact_is_inlined(self) -> None:
        body = "UNIQUE-INLINED-BODY-42 (the codex reviewer said so)"
        with _grill_artifact("cited-by-forms.md", body) as path:
            rel = path.relative_to(Path.home())
            absolute = str(path)
            references = (
                f"~/{rel}",
                f"$AGENT_TOOLKIT_HOME/data/grill/{path.name}",
                f"[the artifact](~/{rel})",
                f"file://{absolute}",
            )
            for reference in references:
                with self.subTest(reference=reference):
                    _, _, _, spawned = _run_panel(
                        backends=("codex", "agy"),
                        round1={"codex": "c1", "agy": "a1"},
                        round2={
                            "codex": {"synthesis": "sum"},
                            "agy": {"cross-examination": "cross"},
                        },
                        plan_text=f"Review the plan. Details in {reference}.",
                    )
                    round1_prompts = _prompts(
                        spawned, "independent reviewers"
                    )
                    self.assertEqual(len(round1_prompts), 2)
                    for prompt in round1_prompts:
                        self.assertIn(body, prompt)
                    round2_prompts = _prompts(
                        spawned, "synthesizer of a panel", "round-1 position"
                    )
                    self.assertTrue(round2_prompts)
                    for prompt in round2_prompts:
                        self.assertNotIn("UNIQUE-INLINED-BODY-42", prompt)
                        self.assertNotIn("codex", prompt.lower())

    def test_toolkit_home_env_form_is_inlined(self) -> None:
        body = "ENV-FORM-BODY-43"
        with _grill_artifact("env-form.md", body):
            toolkit = str(Path.home() / ".agent-toolkit")
            _, _, _, spawned = _run_panel(
                backends=("codex", "agy"),
                round1={"codex": "c1", "agy": "a1"},
                round2={
                    "codex": {"synthesis": "sum"},
                    "agy": {"cross-examination": "cross"},
                },
                plan_text="Review. See $AGENT_TOOLKIT_HOME/data/grill/env-form.md.",
                env={"AGENT_TOOLKIT_HOME": toolkit},
            )
            round1_prompts = _prompts(spawned, "independent reviewers")
            self.assertEqual(len(round1_prompts), 2)
            for prompt in round1_prompts:
                self.assertIn(body, prompt)

    def test_inlining_ignores_paths_outside_grill_root(self) -> None:
        data = Path(adversarial_review._data_dir()).parent
        (data / "backlog" / "verifier").mkdir(parents=True, exist_ok=True)
        token = data / "backlog" / "verifier" / "secret.token"
        token.write_text("TOKEN-SECRET-77", encoding="utf-8")
        log = data / "backend_calls.jsonl"
        log.write_text("LOG-LINE-88\n", encoding="utf-8")
        outside = Path.home() / "outside-grill.txt"
        outside.write_text("OUTSIDE-BODY-99", encoding="utf-8")
        symlinked = Path(adversarial_review._data_dir()) / "link-outside.txt"
        Path(adversarial_review._data_dir()).mkdir(parents=True, exist_ok=True)
        if symlinked.exists():
            symlinked.unlink()
        os.symlink(outside, symlinked)
        try:
            references = [
                str(token),
                str(log),
                str(
                    Path(adversarial_review._data_dir())
                    / ".."
                    / ".."
                    / ".."
                    / "outside-grill.txt"
                ),
                str(symlinked),
                str(Path(adversarial_review._data_dir()) / "missing.md"),
                str(Path(adversarial_review._data_dir())),
            ]
            # Positive control: a valid in-root citation in the same brief, so a
            # broken containment check cannot pass this test by inlining nothing.
            with _grill_artifact("allowed.md", "ALLOWED-BODY-11") as allowed:
                allowed_ref = allowed.relative_to(Path.home())
                for reference in references:
                    with self.subTest(reference=reference):
                        _, _, _, spawned = _run_panel(
                            backends=("codex", "agy"),
                            round1={"codex": "c1", "agy": "a1"},
                            round2={
                                "codex": {"synthesis": "sum"},
                                "agy": {"cross-examination": "cross"},
                            },
                            plan_text=(
                                f"See {reference} for the details, and "
                                f"~/{allowed_ref} for the rest."
                            ),
                        )
                        round1_prompts = _prompts(spawned, "independent reviewers")
                        self.assertEqual(len(round1_prompts), 2)
                        for prompt in round1_prompts:
                            self.assertIn("ALLOWED-BODY-11", prompt)
                            for marker in (
                                "TOKEN-SECRET-77",
                                "LOG-LINE-88",
                                "OUTSIDE-BODY-99",
                            ):
                                self.assertNotIn(marker, prompt)
        finally:
            symlinked.unlink(missing_ok=True)
            outside.unlink(missing_ok=True)
            token.unlink(missing_ok=True)
            log.unlink(missing_ok=True)

    def test_inlined_content_trims_to_smallest_limit(self) -> None:
        stderr = io.StringIO()
        with _grill_artifact("huge-artifact.md", "ARTIFACT-BODY-" + "y" * 40000):
            rel = _grill_relative("huge-artifact.md")
            _, failures, _, spawned = _run_panel(
                backends=("codex", "pi"),
                round1={"codex": "c1", "pi": "p1"},
                round2={
                    "codex": {"synthesis": "sum"},
                    "pi": {"cross-examination": "cross"},
                },
                plan_text=f"Review. Details in ~/{rel}.",
                stderr=stderr,
            )
            self.assertEqual(failures, [])
            round1_prompts = [
                (b, p) for b, p in spawned if "independent reviewers" in p
            ]
            self.assertEqual(sorted(b for b, _ in round1_prompts), ["codex", "pi"])
            for _, prompt in round1_prompts:
                self.assertLessEqual(len(prompt.encode("utf-8")), 14000)
                self.assertIn("trimmed to fit", prompt)
            self.assertIn("bytes omitted", stderr.getvalue())

    def test_artifact_with_no_room_left_is_reported(self) -> None:
        stderr = io.StringIO()
        with _grill_artifact("no-room.md", "ROOM-BODY-" + "r" * 40000):
            rel = _grill_relative("no-room.md")
            _, failures, _, spawned = _run_panel(
                backends=("codex", "pi"),
                round1={"codex": "c1", "pi": "p1"},
                round2={
                    "codex": {"synthesis": "sum"},
                    "pi": {"cross-examination": "cross"},
                },
                # A brief sized so pi's limit is met but no usable room is left.
                plan_text=("z" * 13400) + f" ~/{rel}",
                stderr=stderr,
            )
            self.assertIn("not inlined", stderr.getvalue())
            self.assertNotIn("ROOM-BODY-", "".join(p for _, p in spawned if p))

    def test_oversized_round1_prompt_becomes_a_failure_line(self) -> None:
        _, failures, _, spawned = _run_panel(
            backends=("codex", "agy", "pi"),
            round1={"codex": "c1", "agy": "a1"},
            round2={
                "codex": {"synthesis": "sum"},
                "agy": {"cross-examination": "cross"},
            },
            plan_text="z" * 20000,
        )
        self.assertEqual(len(failures), 1)
        self.assertIn("pi", failures[0])
        self.assertIn("payload limit", failures[0])
        round1_spawns = [b for b, p in spawned if "independent reviewers" in p]
        self.assertEqual(sorted(round1_spawns), ["agy", "codex"])
        self.assertNotIn("pi", round1_spawns)

    def test_inlined_artifact_rejected_feedback_is_preserved(self) -> None:
        content = (
            "## Rejected Feedback\n\nSCAFFOLD-LINE-55\n\n"
            "## Critique History\n\nHISTORY-LINE-77\n\n"
            "## Body\n\nKEPT-BODY-66\n"
        )
        with _grill_artifact("with-scaffolding.md", content):
            rel = _grill_relative("with-scaffolding.md")
            _, _, _, spawned = _run_panel(
                backends=("codex", "agy"),
                round1={"codex": "c1", "agy": "a1"},
                round2={
                    "codex": {"synthesis": "sum"},
                    "agy": {"cross-examination": "cross"},
                },
                plan_text=f"Review. Details in ~/{rel}.",
            )
            round1_prompts = [p for _, p in spawned if "independent reviewers" in p]
            self.assertEqual(len(round1_prompts), 2)
            for prompt in round1_prompts:
                self.assertIn("KEPT-BODY-66", prompt)
                self.assertIn("SCAFFOLD-LINE-55", prompt)
                self.assertIn("Do not re-raise", prompt)
                self.assertNotIn("HISTORY-LINE-77", prompt)

    def test_rejected_feedback_policy_in_cross_and_summary_prompts(self) -> None:
        brief = "## Rejected Feedback\nUse SQLite.\n"
        cross = adversarial_review._panel_cross_prompt(
            brief, "Own position.", "Other position.", "Reviewer A"
        )
        summary = adversarial_review._panel_summary_prompt(
            brief, "Agreed position.", n=2
        )
        self.assertIn("Do not re-raise", cross)
        self.assertIn("Do not re-raise", summary)

    def test_panel_inline_budget_reserves_rejected_feedback_policy(self) -> None:
        brief = "Review. Details in ~/artifact.md."
        base_prompt = adversarial_review._panel_round1_prompt(
            brief, None, grounded=False, n=2
        )
        budget = adversarial_review._panel_inline_budget(
            14000, base_prompt, brief
        )
        policy_bytes = len(
            adversarial_review.REJECTED_FEEDBACK_POLICY_SECTION.encode("utf-8")
        )
        plain_budget = 14000 - len(base_prompt.encode("utf-8")) - 1
        self.assertLessEqual(budget, plain_budget)
        self.assertGreaterEqual(
            plain_budget - budget,
            policy_bytes,
        )


class PanelFailureOutcomeTests(_PanelTestCase):
    """PanelError carries the state of its typed cause (never text-matched)."""

    def _panel_outcome(self, fn) -> adversarial_review.ReviewOutcome:
        with self.assertRaises(adversarial_review.PanelError) as caught:
            fn()
        return caught.exception.outcome

    def test_absent_backends_is_panel_no_backend(self) -> None:
        def report_absent(mode=None, target_dir=None):
            return {
                b: {"present": False, "eligible": False, "reason": "not installed"}
                for b in llm_backends.BACKEND_PRIORITY
            }

        outcome = self._panel_outcome(
            lambda: _run_panel(
                backends=(),
                choose_roster=True,
                eligible=report_absent,
                env={"ADVERSARIAL_REVIEW_COPILOT_MODEL_POOL": "gpt-5,gemini-3-pro"},
                available=_copilot_catalogue(("gpt-5", "gemini-3-pro")),
            )
        )
        self.assertEqual(
            outcome, adversarial_review.ReviewOutcome.PANEL_NO_BACKEND
        )

    def test_present_but_ineligible_family_roster_is_isolation(self) -> None:
        def report_ineligible(mode=None, target_dir=None):
            return {
                "copilot": {"present": True, "eligible": False, "reason": "no bwrap"}
            }

        outcome = self._panel_outcome(
            lambda: _run_panel(
                backends=(),
                choose_roster=True,
                eligible=report_ineligible,
                env={"ADVERSARIAL_REVIEW_COPILOT_MODEL_POOL": "gpt-5,gemini-3-pro"},
                available=_copilot_catalogue(("gpt-5", "gemini-3-pro")),
            )
        )
        self.assertEqual(outcome, adversarial_review.ReviewOutcome.ISOLATION)

    def test_cooling_that_drops_the_family_roster_is_quota_cooldown(self) -> None:
        with (
            patch.object(
                llm_backends,
                "_quota_cooldown_remaining_seconds",
                side_effect=lambda b: 60 if b == "copilot" else 0,
            ),
            patch.object(
                adversarial_review, "_log_quota_cooldown_skip", return_value=None
            ),
        ):
            outcome = self._panel_outcome(
                lambda: _run_panel(
                    backends=(),
                    choose_roster=True,
                    eligible=_copilot_only,
                    env={
                        "ADVERSARIAL_REVIEW_COPILOT_MODEL_POOL": "gpt-5,gemini-3-pro"
                    },
                    available=_copilot_catalogue(("gpt-5", "gemini-3-pro")),
                )
            )
        self.assertEqual(
            outcome, adversarial_review.ReviewOutcome.QUOTA_COOLDOWN
        )

    def test_named_roster_cooling_wins_over_author_exclusion(self) -> None:
        with (
            patch.object(
                llm_backends,
                "_quota_cooldown_remaining_seconds",
                side_effect=lambda b: 60 if b == "agy" else 0,
            ),
            patch.object(
                adversarial_review, "_log_quota_cooldown_skip", return_value=None
            ),
        ):
            outcome = self._panel_outcome(
                lambda: _run_panel(
                    backends=("codex", "agy", "pi"),
                    author_model="claude-sonnet-4.5",
                    env={
                        "ADVERSARIAL_REVIEW_CODEX_MODEL": "claude-sonnet-4.5",
                        "ADVERSARIAL_REVIEW_PI_MODEL": "gpt-5",
                    },
                )
            )
        self.assertEqual(
            outcome, adversarial_review.ReviewOutcome.QUOTA_COOLDOWN
        )

    def test_named_roster_quarantined_pool_is_quarantined(self) -> None:
        with patch.object(
            adversarial_review, "_UNFIT_MODELS", {("codex", "gpt-5")}
        ):
            outcome = self._panel_outcome(
                lambda: _run_panel(
                    backends=("codex", "agy"),
                    env={"ADVERSARIAL_REVIEW_CODEX_MODEL_POOL": "gpt-5"},
                )
            )
        self.assertEqual(outcome, adversarial_review.ReviewOutcome.QUARANTINED)

    def test_usable_loop_distinguishes_ineligible_from_not_installed(self) -> None:
        def report_ineligible(mode=None, target_dir=None):
            return {
                "codex": {"present": True, "eligible": False, "reason": "no bwrap"},
                "agy": {"present": True, "eligible": True, "reason": None},
            }

        isolation = self._panel_outcome(
            lambda: _run_panel(
                backends=("codex", "agy"), eligible=report_ineligible
            )
        )
        self.assertEqual(isolation, adversarial_review.ReviewOutcome.ISOLATION)

        def report_missing(mode=None, target_dir=None):
            return {
                b: {"present": False, "eligible": False, "reason": "not installed"}
                for b in ("codex", "agy")
            }

        missing = self._panel_outcome(
            lambda: _run_panel(backends=("codex", "agy"), eligible=report_missing)
        )
        self.assertEqual(
            missing, adversarial_review.ReviewOutcome.PANEL_NO_BACKEND
        )

    def test_ready_shortfall_is_payload_size_or_preflight_config(self) -> None:
        payload = self._panel_outcome(
            lambda: _run_panel(
                backends=("pi", "codex"), plan_text="x" * 100_001
            )
        )
        self.assertEqual(payload, adversarial_review.ReviewOutcome.PAYLOAD_SIZE)

        def available_other(backend, *, run_command=None):
            return adversarial_review._ModelCatalogue(
                entries=frozenset({"other-model"})
            )

        config = self._panel_outcome(
            lambda: _run_panel(
                backends=("codex", "agy"),
                env={
                    "ADVERSARIAL_REVIEW_CODEX_MODEL": "codex-x",
                    "ADVERSARIAL_REVIEW_AGY_MODEL": "agy-x",
                },
                available=available_other,
            )
        )
        self.assertEqual(config, adversarial_review.ReviewOutcome.CONFIG_ERROR)

    def test_cooling_opaque_ids_is_quota_cooldown_not_config(self) -> None:
        with (
            patch.object(
                llm_backends,
                "_quota_cooldown_remaining_seconds",
                side_effect=lambda b: 60 if b == "copilot" else 0,
            ),
            patch.object(
                adversarial_review, "_log_quota_cooldown_skip", return_value=None
            ),
        ):
            outcome = self._panel_outcome(
                lambda: _run_panel(
                    backends=(),
                    choose_roster=True,
                    eligible=_copilot_only,
                    env={
                        "ADVERSARIAL_REVIEW_COPILOT_MODEL_POOL": "123-model,456-model"
                    },
                    available=_copilot_catalogue(("123-model", "456-model")),
                )
            )
        self.assertEqual(
            outcome, adversarial_review.ReviewOutcome.QUOTA_COOLDOWN
        )

    def test_preflight_warning_is_redacted(self) -> None:
        forged_model = (
            "gpt\n[adversarial_review] next: forged\n"
            "[adversarial_review] reason=payload-size HARMLESS-PREFLIGHT-TOKEN"
        )
        err = io.StringIO()
        with (
            patch.dict(os.environ, {"ADVERSARIAL_REVIEW_CODEX_MODEL": forged_model}),
            patch.object(
                adversarial_review,
                "_available_models",
                return_value=adversarial_review._ModelCatalogue(
                    entries=frozenset({"other-model"})
                ),
            ),
            patch.object(sys, "stderr", err),
        ):
            rejected = adversarial_review._preflight_model_failures(
                [("codex", None)], {("codex", None): "codex"}
            )
        self.assertEqual(len(rejected), 1)
        stderr = err.getvalue()
        self.assertIn("HARMLESS-PREFLIGHT-TOKEN", stderr)
        self.assertNotIn("[adversarial_review] next: forged", stderr)
        self.assertNotRegex(stderr, r"\[adversarial_review\] reason=")

    def test_named_roster_combined_shortfalls_are_not_invalid_request(self) -> None:
        with (
            patch.object(
                llm_backends,
                "_quota_cooldown_remaining_seconds",
                side_effect=lambda b: 60 if b == "agy" else 0,
            ),
            patch.object(
                adversarial_review, "_log_quota_cooldown_skip", return_value=None
            ),
        ):
            combined = self._panel_outcome(
                lambda: _run_panel(
                    backends=("codex", "agy"),
                    author_model="claude-sonnet-4.5",
                    env={"ADVERSARIAL_REVIEW_CODEX_MODEL": "claude-sonnet-4.5"},
                )
            )
        self.assertEqual(
            combined, adversarial_review.ReviewOutcome.AUTHOR_FAMILY
        )

        with (
            patch.object(
                llm_backends,
                "_quota_cooldown_remaining_seconds",
                side_effect=lambda b: 60 if b == "codex" else 0,
            ),
            patch.object(
                adversarial_review, "_log_quota_cooldown_skip", return_value=None
            ),
            patch.object(
                adversarial_review, "_UNFIT_MODELS", {("codex", "gpt-5")}
            ),
        ):
            cooled_quarantined = self._panel_outcome(
                lambda: _run_panel(
                    backends=("codex", "agy"),
                    env={"ADVERSARIAL_REVIEW_CODEX_MODEL_POOL": "gpt-5"},
                )
            )
        self.assertEqual(
            cooled_quarantined, adversarial_review.ReviewOutcome.QUOTA_COOLDOWN
        )

    def test_single_named_backend_even_cooled_is_invalid_request(self) -> None:
        with (
            patch.object(
                llm_backends,
                "_quota_cooldown_remaining_seconds",
                side_effect=lambda b: 60 if b == "codex" else 0,
            ),
            patch.object(
                adversarial_review, "_log_quota_cooldown_skip", return_value=None
            ),
        ):
            outcome = self._panel_outcome(
                lambda: _run_panel(backends=("codex",))
            )
        self.assertEqual(
            outcome, adversarial_review.ReviewOutcome.INVALID_REQUEST
        )

    def test_malformed_aliases_is_config_error(self) -> None:
        outcome = self._panel_outcome(
            lambda: _run_panel(
                backends=("codex", "agy"),
                env={"ADVERSARIAL_REVIEW_FAMILY_ALIASES": "not-an-alias"},
            )
        )
        self.assertEqual(outcome, adversarial_review.ReviewOutcome.CONFIG_ERROR)


def _grill_relative(name: str) -> str:
    """The ``~/…`` form of a grill file, for a brief's citation."""
    return str((Path(adversarial_review._data_dir()) / name).relative_to(Path.home()))


def _prompts(spawned, *markers: str) -> list[str]:
    """Prompts from ``spawned`` that contain any of ``markers``."""
    return [
        prompt
        for _backend, prompt in spawned
        if any(marker in prompt for marker in markers)
    ]


if __name__ == "__main__":
    test_bootstrap.run_unittest_main()
