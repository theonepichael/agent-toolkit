#!/usr/bin/env python3
"""Wiring checks for the supported opencode trust plugin and CLI."""

import re
import shutil
import subprocess
import sys
import tomllib
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
LINKS = tomllib.loads((REPO_ROOT / "links.toml").read_text())["link"]


def _source(path: str) -> str:
    return (REPO_ROOT / path).read_text()


def test_opencode_trust_files_are_installed() -> None:
    installed = {
        (link["src"], link["dest"])
        for link in LINKS
        if link.get("harness") == "opencode"
    }
    for source, dest in (
        (
            "opencode/plugins/trust-session.ts",
            "~/.config/opencode/plugins/trust-session.ts",
        ),
        (
            "opencode/tui/permission-gate/tui.ts",
            "~/.config/opencode/plugins/permission-gate/tui.ts",
        ),
        (
            "opencode/tui/trust-session/tui.ts",
            "~/.config/opencode/plugins/trust-session/tui.ts",
        ),
        ("opencode/trust-state.ts", "~/.config/opencode/trust-state.ts"),
        (
            "agent-scripts/opencode_trust.py",
            "~/.agent-toolkit/scripts/opencode_trust.py",
        ),
    ):
        assert (source, dest) in installed
    # v2 ignores tui.json when a migrated cli.json exists, so the repo must
    # not ship one at all: the plugins load through v2's plugins/<name>
    # auto-discovery, and the only managed cli.json content is the keybind
    # merge in install.py.
    assert not (REPO_ROOT / "opencode/tui.json").exists()


def test_state_path_has_one_definition() -> None:
    state = _source("opencode/trust-state.ts")
    assert ".local/state/agent-toolkit/trust-sessions" in state
    for path in (
        "opencode/plugins/trust-session.ts",
        "opencode/tui/permission-gate/tui.ts",
        "opencode/tui/trust-session/tui.ts",
        "opencode/plugin/guard-rails.ts",
    ):
        assert ".local/state/agent-toolkit/trust-sessions" not in _source(path)


def test_permission_plugin_only_handles_permission_events() -> None:
    source = _source("opencode/plugins/trust-session.ts")
    # v2 registers a hook on the permission domain, so it only ever sees
    # permission evaluations; it must allow trusted sessions and leave
    # everything else (including question prompts) to core.
    assert 'ctx.permission.hook("evaluate"' in source
    assert 'event.effect = "allow"' in source
    assert "question" not in source


def test_tui_plugins_declare_palette_commands() -> None:
    permission = _source("opencode/tui/permission-gate/tui.ts")
    trust = _source("opencode/tui/trust-session/tui.ts")
    model_picker = _source("opencode/tui/model-picker/tui.ts")
    assert 'slash: { name: "permission-gate" }' in permission
    assert 'slash: { name: "trust-session" }' in trust
    assert 'slash: { name: "model-info" }' in model_picker
    assert "writeTrustState" in permission
    assert "writeTrustState" in trust


def test_tui_plugins_are_auto_discovered_and_the_keybind_is_managed() -> None:
    """v2 loads the TUI plugins with no config entry; the keybind is a merge.

    With a migrated cli.json present, v2 ignores tui.json entirely, so the
    install contract is: plugin files land in ``plugins/<name>/tui.ts``
    (v2 auto-discovery), and the ``ctrl+o`` transcript-verbosity keybind
    -- the v2 successor of v1's session_toggle_generic_tool_output -- is
    merged into the user's own cli.json by install.py, never shipped as a
    repo file.
    """
    installer = _source("install.py")
    assert 'OPENCODE_CLI_KEYBIND: tuple[str, str] = ("session.verbosity.cycle", "ctrl+o")' in installer
    assert "merge_opencode_cli_config(ctx)" in installer
    for name in ("permission-gate", "trust-session", "model-picker"):
        source = f"opencode/tui/{name}/tui.ts"
        dest = f"~/.config/opencode/plugins/{name}/tui.ts"
        assert (source, dest) in {
            (link["src"], link["dest"])
            for link in LINKS
            if link.get("harness") == "opencode"
        }, f"{source} must install into v2's auto-discovery plugins/ dir"


def test_model_picker_is_installed() -> None:
    installed = {
        (link["src"], link["dest"])
        for link in LINKS
        if link.get("harness") == "opencode"
    }
    assert (
        "opencode/tui/model-picker/tui.ts",
        "~/.config/opencode/plugins/model-picker/tui.ts",
    ) in installed



def test_server_guard_uses_session_scoped_trust_state() -> None:
    source = _source("opencode/plugin/guard-rails.ts")
    assert "readTrustState(event.sessionID)" in source
    assert 'ctx.tool.hook("execute.before"' in source


# ── capability invariant: a slash command must be dispatchable ───────────────
#
# Under v2, a TUI plugin command's `slash: { name }` registers a real typed
# slash command (verified in an isolated v2 probe: typing the name and
# pressing enter dispatched it) as well as a ctrl+p palette row. A command
# that advertises a slash name and binds nothing is still a feature the
# user cannot reliably discover -- the palette and the cheatsheet in
# opencode/CLAUDE_CODE_PARITY.md document a keybinding as the primary
# invocation. Requiring a real keybinding is what keeps that documented
# path honest.

TUI_PLUGIN_DIR = REPO_ROOT / "opencode" / "tui"

# ── leader-chord denylist, derived from the parity doc ───────────────────────
#
# A harness plugin must not bind a leader chord opencode already owns: the chord
# silently stops doing what the user expects. That is not hypothetical -- a
# hand-typed denylist here shipped trust-session on <leader>y, which core binds
# to messages_copy, with the whole suite green.
#
# So the denylist is PARSED from the generated table in
# opencode/CLAUDE_CODE_PARITY.md, not hand-typed -- plus one tracked exception,
# CATALOGUE_RESERVED below, for chords the 2.4.4 binary binds on a surface that
# table's generator does not read. The literals here are verification
# snapshots, not the source: they exist to catch a table that was wrongly
# edited, which a bare "is it non-empty" check cannot.
#
# Provenance: the keybind definitions object in the binary itself. The
# opencode.ai/docs/keybinds cross-check was made once against 1.18.35 (184
# keybinds, 26 leader chords, agreeing exactly); the pinned 2.4.4 table (183
# keybinds, 28 chords) is verified from the binary and its npm-packed platform
# package, not re-checked against the docs.
#
# The table itself is generated by agent-scripts/gen_keybinds.py from a real
# opencode binary. CI runs `gen_keybinds.py --check --fetch-pinned` against the
# pinned release; test_leader_chord_table_is_not_stale below compares the build
# installed locally. A newer upstream release nobody has pinned or installed yet
# is invisible to both; the scheduled opencode-upstream-chords workflow reports
# it (`--check --fetch-latest`) without gating anything.

# Verification snapshot of the upstream letter set at 2.4.4. NOT the source: the
# guard's denylist is _taken_chords(), parsed from the doc plus
# CATALOGUE_RESERVED.
CORE_LETTERS = frozenset("abcegilmnqrstuwxy")

_PARITY = REPO_ROOT / "opencode" / "CLAUDE_CODE_PARITY.md"


def _anchored_block(anchor: str) -> str:
    """Return the body of one <!-- anchor:begin/end --> block in the parity doc.

    Presence is not enough: a duplicated or inverted pair would let the regex
    silently select an unintended span, which is the same class of silent-green
    failure as an empty denylist. So require exactly one begin, exactly one end,
    and begin before end.
    """
    doc = _PARITY.read_text()
    begin, end = f"<!-- {anchor}:begin -->", f"<!-- {anchor}:end -->"
    if doc.count(begin) != 1 or doc.count(end) != 1:
        raise AssertionError(
            f"opencode/CLAUDE_CODE_PARITY.md must contain exactly one {begin} and one "
            f"{end} pair for the {anchor!r} block; found {doc.count(begin)} and "
            f"{doc.count(end)}. The denylist is derived from that block, so a missing "
            f"or duplicated anchor silently changes which chords are considered taken."
        )
    start, stop = doc.index(begin), doc.index(end)
    if start > stop:
        raise AssertionError(
            f"opencode/CLAUDE_CODE_PARITY.md has {end} before {begin} for the "
            f"{anchor!r} block; begin must precede end."
        )
    return doc[start + len(begin) : stop]


def _cells(row: str) -> list[str]:
    """Split a markdown table row into stripped, unbackticked cells."""
    return [cell.strip().strip("`") for cell in row.strip().strip("|").split("|")]


def _chord_token(cell: str) -> str | None:
    """Normalise a first-cell chord to its BARE token ('<leader>y' -> 'y').

    Both sides of every comparison must be bare tokens. Storing '<leader>y' here
    while the binding under test normalises to 'y' would make every membership
    test false and the guard would pass for every chord -- green and broken.
    """
    if not cell.startswith("<leader>"):
        return None
    return cell.removeprefix("<leader>").strip()


def _core_chords() -> dict[str, set[str]]:
    """Bare chord token -> core command names that own it, from the doc table."""
    mapping: dict[str, set[str]] = {}
    for row in _anchored_block("leader-chords-core").splitlines():
        if not row.strip().startswith("|"):
            continue
        cells = _cells(row)
        token = _chord_token(cells[0])
        if token is None or set(token) <= set("-: "):
            continue
        assert token, f"core chord row has an empty token: {row!r}"
        assert " " not in token and "\u2026" not in token, (
            f"core chord token {token!r} is not a single bare token. A compressed "
            f"row like `<leader>1`\u2026`<leader>9` would capture a garbage token; the "
            f"generator emits one row per chord, so emit one row here too."
        )
        assert len(cells) > 1 and cells[1], f"core chord row has no command: {row!r}"
        mapping.setdefault(token, set()).add(cells[1])
    assert mapping, "the core chord block yielded no chords at all"
    return mapping


def _core_chord_rows() -> list[tuple[str, str]]:
    """Every (bare token, command) row in the core block, in document order.

    Kept as a list, not a dict, so a duplicated chord can be detected -- a dict
    would silently collapse the duplicate and leave the derived set unchanged, so
    the set-equality snapshot would not notice it.
    """
    rows: list[tuple[str, str]] = []
    for row in _anchored_block("leader-chords-core").splitlines():
        if not row.strip().startswith("|"):
            continue
        cells = _cells(row)
        token = _chord_token(cells[0])
        if token is None or set(token) <= set("-: "):
            continue
        rows.append((token, cells[1] if len(cells) > 1 else ""))
    return rows


def _core_chord_tokens() -> frozenset[str]:
    return frozenset(token for token, _ in _core_chord_rows())


# Leader chords the 2.4.4 binary binds on a surface the generator does not read:
# its compiled command/description catalogue, outside the one
# ``{leader:<helper>(...)}`` object the extractor parses. Measured: the 1.18.32
# binary had 28 ``<leader>`` occurrences, all inside that object; 2.4.4 has 126,
# and these five appear only outside it. Reserving them is safe by this module's
# own rule (over-reporting a chord is safe, missing one is not) and keeps a
# plugin from claiming a chord core already uses while the catalogue extractor
# is still a follow-up. Bare tokens, like the doc table's.
CATALOGUE_RESERVED = frozenset({"f", "down", "up", "left", "right"})


def _taken_chords() -> frozenset[str]:
    """Every leader chord that is taken, letters and non-letters alike."""
    return _core_chord_tokens() | CATALOGUE_RESERVED


def _balanced(text: str, opener: str, closer: str, start: int) -> str:
    """Return the substring of the bracket pair beginning at `start`."""
    depth = 0
    for index in range(start, len(text)):
        if text[index] == opener:
            depth += 1
        elif text[index] == closer:
            depth -= 1
            if depth == 0:
                return text[start : index + 1]
    raise AssertionError(f"unbalanced {opener}{closer} starting at offset {start}")


def _keymap_layer(source: str) -> str:
    """The object literal passed to ctx.keymap.layer(() => ({ ... }))."""
    match = re.search(r"\.keymap\.layer\s*\(", source)
    assert match is not None, "no ctx.keymap.layer call found"
    start = source.index("{", match.end())
    return _balanced(source, "{", "}", start)


def _object_array_items(body: str, key: str) -> list[str]:
    """Balanced object literals inside the array assigned to `key`.

    A bare ``{...}`` regex would stop at the nested ``slash: { name }``
    object and split a command in half, so track brace depth.
    """
    match = re.search(rf"\b{key}\s*:\s*\[", body)
    assert match is not None, f"no {key}: [ array found"
    array = _balanced(body, "[", "]", match.end() - 1)
    items: list[str] = []
    depth = 0
    start: int | None = None
    for index, char in enumerate(array):
        if char == "{":
            if depth == 0:
                start = index
            depth += 1
        elif char == "}" and depth > 0:
            depth -= 1
            if depth == 0 and start is not None:
                items.append(array[start : index + 1])
                start = None
    return items


def _string_array(body: str, key: str) -> list[str]:
    match = re.search(rf"\b{key}\s*:\s*\[", body)
    assert match is not None, f"no {key}: [ array found"
    return re.findall(r'"([^"]+)"', _balanced(body, "[", "]", match.end() - 1))


def _command_id(entry: str) -> str:
    match = re.search(r'\bid\s*:\s*"([^"]+)"', entry)
    assert match is not None, f"command without an id: {entry!r}"
    return match.group(1)


def _command_bind(entry: str) -> str | None:
    match = re.search(r'\bbind\s*:\s*"([^"]+)"', entry)
    return None if match is None else match.group(1)


def _slash_name_commands(layer: str) -> list[str]:
    """Command ids in this layer that advertise a slash name."""
    return [
        _command_id(entry)
        for entry in _object_array_items(layer, "commands")
        if re.search(r"\bslash\s*:\s*\{", entry)
    ]


def _binding_cmds(layer: str) -> list[str]:
    """Command ids reachable by a keybinding in this layer.

    v2 puts the binding on the command (``bind: "<leader>p"``) and lists the
    command ids in the layer's ``bindings`` array; either makes it dispatchable.
    """
    ids = set(_string_array(layer, "bindings"))
    for entry in _object_array_items(layer, "commands"):
        if _command_bind(entry) is not None:
            ids.add(_command_id(entry))
    return sorted(ids)


def _binding_keys(layer: str) -> list[str]:
    keys = []
    for entry in _object_array_items(layer, "commands"):
        bind = _command_bind(entry)
        if bind is not None:
            keys.append(bind)
    return keys


def _tui_plugin_files() -> list[Path]:
    files = sorted(TUI_PLUGIN_DIR.glob("*/tui.ts"))
    # Floor, so a rename or an emptied directory cannot make the invariant below
    # pass by finding nothing. The glob is kept as well, so a newly added plugin
    # is covered without editing this test.
    assert {path.parent.name for path in files} >= {
        "trust-session",
        "permission-gate",
    }, f"opencode/tui/ no longer holds the known plugins; found {[p.parent.name for p in files]}"
    return files


@pytest.mark.regression(
    "tui-slashname-without-keybinding",
    "permission-gate.ts: command 'permission-gate.toggle' advertises a slashName but "
    "no binding in its layer dispatches it; bound commands are none. Add a binding "
    "whose cmd is that command's name, or drop the slashName.",
)
def test_every_tui_slash_command_has_a_keybinding() -> None:
    """A slashName is only reachable if some binding dispatches it.

    `bindings` is layer-level, not per-command, so a bare "the bindings array is
    non-empty" check would go green the moment a second unbound slashName command
    joined the same layer -- reproducing this exact bug. Pair them instead.
    """
    for path in _tui_plugin_files():
        layer = _keymap_layer(path.read_text())
        bound = set(_binding_cmds(layer))
        for name in _slash_name_commands(layer):
            assert name in bound, (
                f"{path.parent.name}: command {name!r} advertises a slashName but no binding "
                f"in its layer dispatches it; bound commands are {sorted(bound) or 'none'}. "
                "Add a binding whose cmd is that command's name, or drop the slashName."
            )


def test_core_chord_table_matches_verified_snapshot() -> None:
    """The parsed core table must match the upstream snapshot, letter for letter.

    A non-emptiness floor is not enough: deleting 15 of 16 rows still leaves a
    non-empty set, the guard still passes, and everything is green -- which is
    exactly how a chord collision shipped before. Set-equality is what detects a
    table that was wrongly edited.
    """
    rows = _core_chord_rows()
    tokens = _core_chord_tokens()
    assert len(tokens) >= 16, (
        f"core chord table yielded only {len(tokens)} chords ({''.join(sorted(tokens))}); "
        "expected at least 16 letters"
    )
    letters = frozenset(t for t in tokens if len(t) == 1 and t.isalpha())
    assert letters == CORE_LETTERS, (
        f"core chord letters {''.join(sorted(letters))} do not match the verified "
        f"snapshot {''.join(sorted(CORE_LETTERS))}. If opencode genuinely changed, "
        f"update CORE_LETTERS and the doc table together and note the refresh."
    )


def test_catalogue_reserved_chords_are_not_in_the_generated_table() -> None:
    """Two sources of "taken" must not silently overlap.

    ``CATALOGUE_RESERVED`` exists only because the generator reads the ingest
    table, not the compiled description catalogue the 2.4.4 binary also binds
    leader chords from. If a regenerated table starts listing one of these, the
    extractor has grown to cover that surface: drop the reservation then rather
    than keeping a second, drifting source of truth.
    """
    overlap = _core_chord_tokens() & CATALOGUE_RESERVED
    assert not overlap, (
        f"the generated core table now lists {sorted(overlap)}, which "
        "CATALOGUE_RESERVED also reserves; remove them from the reservation and "
        "note that the extractor covers the description catalogue"
    )


def test_catalogue_only_chord_is_refused_by_the_binding_guard() -> None:
    """The reservation must be enforced, not merely declared.

    ``<leader>f`` is a chord only the binary's description catalogue binds, so it
    is absent from the generated table. Driving it through the same guard the
    real plugin files go through is what proves ``_taken_chords`` still unions
    the reservation in: delete the union and this test fails while the
    disjointness test above stays green.
    """
    source = (
        "export const Synthetic = Plugin.define({\n"
        "  setup(ctx) {\n"
        "    ctx.keymap.layer(() => ({\n"
        '      mode: "global",\n'
        '      commands: [{ id: "synthetic.open", bind: "<leader>f" }],\n'
        '      bindings: ["synthetic.open"],\n'
        "    }))\n"
        "  },\n"
        "})\n"
    )
    with pytest.raises(AssertionError, match="already owns that leader chord"):
        _assert_no_taken_leader_chord("synthetic", source)


def test_core_chord_table_has_no_duplicate_chords() -> None:
    """A duplicated chord row would hide behind the set-equality snapshot.

    The derived denylist is a set, so a second row for the same chord collapses
    silently and the letter set still matches the snapshot. It would also make
    the chord-to-command diagnostic misleading about what is actually bound.
    """
    seen: dict[str, int] = {}
    for token, _ in _core_chord_rows():
        seen[token] = seen.get(token, 0) + 1
    duplicated = {t: n for t, n in seen.items() if n > 1}
    assert not duplicated, f"core chord table has duplicate rows for {duplicated}"


@pytest.mark.regression(
    "harness-chord-collides-with-core-chord",
    "trust-session.ts: binds '<leader>y', but opencode already owns that leader "
    "chord: messages_copy. Pick a free letter or move the core command in tui.json "
    "instead of shadowing it.",
)
def test_tui_bindings_use_unclaimed_leader_chords() -> None:
    """No plugin may take a leader chord opencode already owns.

    Carries the regression marker because this is the assertion that failed when
    trust-session shipped on <leader>y, colliding with core messages_copy. The
    failure names the core command via the table's second column, so the report
    says what was hijacked rather than just a bare letter.
    """
    for path in _tui_plugin_files():
        _assert_no_taken_leader_chord(path.parent.name, path.read_text())


def _assert_no_taken_leader_chord(name: str, source: str) -> None:
    """Refuse any leader binding in ``source`` that is already taken.

    Factored out of the test above so the guard itself can be driven with a
    synthetic layer: the reservation for catalogue-only chords is only enforced
    if this function consults it, and a test that never runs a binding through
    it would not notice the union being dropped.
    """
    core = _core_chords()
    taken = _taken_chords()
    for key in _binding_keys(_keymap_layer(source)):
        if not key.startswith("<leader>"):
            continue
        token = _chord_token(key)
        assert token is not None, f"unnormalizable binding key {key!r}"
        assert token not in taken, (
            f"{name}: binds {key!r}, but opencode already owns that leader "
            f"chord: {', '.join(sorted(core.get(token, {'the description catalogue'})))}. "
            f"Pick a free letter or move the core command in cli.json instead of "
            f"shadowing it."
        )


def test_documented_harness_chords_are_claimable() -> None:
    """Neither doc table may advertise a chord the core already owns.

    Catches a stale chord surviving an edit: the parity doc mentions harness
    chords in three places (section 4 prose, the section 4 table's first cell, and
    the section 8 cheatsheet's SECOND cell), and only the first-cell form is
    visible to a first-cell matcher. A leftover <leader>y here would advertise a
    binding the plugin no longer has, over a chord core owns.
    """
    core = _core_chords()
    taken = _taken_chords()
    for anchor in ("leader-chords-harness", "cheatsheet-chords"):
        for row in _anchored_block(anchor).splitlines():
            if not row.strip().startswith("|"):
                continue
            for cell in _cells(row):
                token = _chord_token(cell)
                if token is None or set(token) <= set("-: "):
                    continue
                assert token not in taken, (
                    f"opencode/CLAUDE_CODE_PARITY.md {anchor!r} block advertises "
                    f"<leader>{token}> in row {row.strip()!r}, but opencode already "
                    f"owns that chord: "
                    f"{', '.join(sorted(core.get(token, {'the description catalogue'})))}"
                )


def test_bound_chords_are_documented_exactly_once() -> None:
    """Each chord a plugin binds must get exactly one row in the harness table.

    Scoped to the harness block rather than every `|` line in the file: the core
    table has the same first-cell shape, and scanning the whole document would let
    a core row satisfy a harness-chord lookup -- or vice versa.
    """
    rows = [row for row in _anchored_block("leader-chords-harness").splitlines() if row.strip().startswith("|")]
    checked = 0
    for path in _tui_plugin_files():
        for key in _binding_keys(_keymap_layer(path.read_text())):
            checked += 1
            pattern = re.compile(rf"^\|\s*`?{re.escape(key)}`?\s*\|")
            entries = [row for row in rows if pattern.match(row.strip())]
            assert len(entries) == 1, (
                f"{path.parent.name}: binds {key!r} but the harness chord table has "
                f"{len(entries)} row(s) for it; expected exactly 1. Rows: {entries}"
            )
    # Floor. Without it this test passes vacuously the moment a plugin loses its
    # bindings -- nothing left to check, so the loop body never runs and it reports
    # green while verifying nothing.
    assert checked > 0, (
        "no keybindings found in opencode/tui/*/tui.ts, so doc/code chord consistency "
        "was not checked at all"
    )


@pytest.mark.allow_real_subprocess  # runs the generator, which reads the opencode binary
def test_leader_chord_table_is_not_stale() -> None:
    """The committed core-chord table must match the installed opencode.

    The collision guard derives its denylist from the parity doc, so a table that
    has fallen behind the installed CLI would leave a harness chord able to
    shadow a built-in with every other test still green. That is exactly how
    <leader>y shipped colliding with messages_copy.

    The table is generated by agent-scripts/gen_keybinds.py and tracks the
    pinned opencode release; CI checks it against that release directly. This
    test covers the build actually installed here, which may be a development
    build or a different release, so it passes --allow-unpinned: without it the
    generator refuses (exit 2) rather than compare against a non-pinned binary.
    A difference here means the TUI this machine runs has chords the committed
    table lacks. The generator is deliberately not run inside the collision
    guard: a parse that silently degrades would yield an empty denylist and a
    guard that passes everything. Here it raises (exit 2), and staleness is exit 1.

    Skips when opencode is not on PATH -- a machine without it cannot have been
    affected by an opencode upgrade -- matching the SDK-pin check's precedent.
    """
    if shutil.which("opencode") is None:
        pytest.skip("opencode CLI not installed; chord-table freshness not enforced")
    result = subprocess.run(
        [
            sys.executable,
            str(REPO_ROOT / "agent-scripts" / "gen_keybinds.py"),
            "--check",
            "--allow-unpinned",
        ],
        capture_output=True,
        text=True,
        timeout=300,
        check=False,
    )
    assert result.returncode == 0, (
        f"gen_keybinds.py --check exited {result.returncode}; the committed "
        f"leader-chord table does not match the installed opencode (exit 1 = "
        f"stale, 2 = could not read it).\n"
        f"--- stdout ---\n{result.stdout}\n--- stderr ---\n{result.stderr}\n"
        f"Regenerate from the pinned release with: "
        f"python3 agent-scripts/gen_keybinds.py --fetch-pinned"
    )
