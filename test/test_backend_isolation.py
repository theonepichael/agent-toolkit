"""Layer 1 of the backend isolation guard: offline, runs on every suite pass.

The contract every backend invocation must meet is defined in
``llm_backends.ISOLATION_CLAUSES``. This module proves the *structure* holds:
the command builder refuses to emit a command for a backend whose capability
descriptor does not cover every clause, so a backend added without a complete
descriptor cannot be invoked at all.

What this file deliberately does NOT prove: that a declared mechanism actually
works. A descriptor claiming ``"tools_execution": ["--no-tools"]`` is taken at its word
here. If a vendor renames or repurposes that flag, the descriptor still looks
complete and these tests still pass -- which is exactly the marker-check
weakness that let the ``--model-index`` behaviour change ship unnoticed. Proving
the mechanism is Layer 2's job (``test_backend_isolation_live.py``), which runs
real canaries against the real binaries behind an opt-in marker.

Measured evidence behind the shipped descriptors is recorded in
``~/.claude/data/grill/2026-08-31-meta-second-opinion-backend-isol-plan.md``.
"""

import json
import sys
from pathlib import Path
from unittest.mock import Mock

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "agent-scripts"))

import llm_backends  # noqa: E402

# ── the contract itself ───────────────────────────────────────────────────


pytestmark = pytest.mark.usefixtures("git_finds_no_repo")


def test_contract_clauses_are_the_agreed_set() -> None:
    """The clause list is the contract. Changing it is a deliberate act, not a
    refactor, so it is pinned here rather than derived from the descriptors."""
    assert llm_backends.ISOLATION_CLAUSES == (
        "tools_execution",
        "tools_reach",
        "context",
        "templates",
        "skills",
        "mcp",
        "session",
    )


def test_every_shipped_backend_has_a_complete_descriptor() -> None:
    incomplete = {
        name: sorted(set(llm_backends.ISOLATION_CLAUSES) - set(spec))
        for name, spec in llm_backends.BACKEND_ISOLATION.items()
        if set(llm_backends.ISOLATION_CLAUSES) - set(spec)
    }
    assert not incomplete, f"backends with uncovered clauses: {incomplete}"


def test_every_backend_priority_entry_has_a_descriptor() -> None:
    """A backend cannot be reachable through resolution without a descriptor."""
    missing = [
        b
        for b in llm_backends.BACKEND_PRIORITY
        if b not in llm_backends.BACKEND_ISOLATION
    ]
    assert not missing, f"in BACKEND_PRIORITY but undeclared: {missing}"


# ── the builder fails closed ──────────────────────────────────────────────


@pytest.mark.parametrize("dropped", llm_backends.ISOLATION_CLAUSES)
def test_builder_refuses_a_descriptor_missing_any_single_clause(
    dropped: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """One parametrised case per clause: dropping any one of them must raise.

    This is the whole point of the descriptor design -- coverage lives in data,
    so an incomplete backend is unbuildable rather than silently unisolated.
    """
    spec = {c: ["--flag"] for c in llm_backends.ISOLATION_CLAUSES if c != dropped}
    monkeypatch.setitem(llm_backends.BACKEND_ISOLATION, "fake", spec)

    with pytest.raises(llm_backends.IsolationError) as excinfo:
        llm_backends.build_isolated_command("fake", "prompt", model=None)

    message = str(excinfo.value)
    assert "fake" in message
    assert dropped in message, "the error must name the unmet clause, not just fail"


def test_builder_refuses_an_unknown_backend() -> None:
    with pytest.raises(llm_backends.IsolationError) as excinfo:
        llm_backends.build_isolated_command("no-such-backend", "prompt", model=None)
    assert "no-such-backend" in str(excinfo.value)


def test_builder_emits_every_declared_flag(monkeypatch: pytest.MonkeyPatch) -> None:
    spec = {c: [f"--{c}"] for c in llm_backends.ISOLATION_CLAUSES}
    spec["_base"] = ["fakebin", "-p"]
    monkeypatch.setitem(llm_backends.BACKEND_ISOLATION, "fake", spec)

    cmd = llm_backends.build_isolated_command("fake", "the prompt", model=None)

    for clause in llm_backends.ISOLATION_CLAUSES:
        assert f"--{clause}" in cmd, f"clause {clause} flag missing from command"
    assert cmd[-1] == "the prompt"


def test_builder_deduplicates_a_flag_covering_several_clauses(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """pi's --no-tools covers tools_execution and skills; it must appear once."""
    spec = {c: ["--all-in-one"] for c in llm_backends.ISOLATION_CLAUSES}
    spec["_base"] = ["fakebin"]
    monkeypatch.setitem(llm_backends.BACKEND_ISOLATION, "fake", spec)

    cmd = llm_backends.build_isolated_command("fake", "p", model=None)

    assert cmd.count("--all-in-one") == 1


# ── OS containment is never assumed ───────────────────────────────────────


def test_containment_backend_refuses_when_platform_cannot_contain(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A containment-dependent backend on a host without working namespaces must
    refuse. A containment path that silently no-ops is worse than none: the call
    believes it is contained and is not."""
    spec = {c: llm_backends.OS_CONTAINED for c in llm_backends.ISOLATION_CLAUSES}
    spec["_base"] = ["fakebin"]
    monkeypatch.setitem(llm_backends.BACKEND_ISOLATION, "fake", spec)
    monkeypatch.setattr(llm_backends, "containment_available", lambda: False)

    with pytest.raises(llm_backends.IsolationError) as excinfo:
        llm_backends.build_isolated_command("fake", "p", model=None)
    assert "contain" in str(excinfo.value).lower()


def test_containment_backend_builds_a_wrapped_command_when_available(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    spec = {c: llm_backends.OS_CONTAINED for c in llm_backends.ISOLATION_CLAUSES}
    spec["_base"] = ["fakebin"]
    monkeypatch.setitem(llm_backends.BACKEND_ISOLATION, "fake", spec)
    monkeypatch.setattr(llm_backends, "containment_available", lambda: True)

    cmd = llm_backends.build_isolated_command("fake", "p", model=None)

    assert cmd[0] == "unshare", "a contained backend must run under the wrapper"


def test_agy_is_declared_containment_dependent() -> None:
    """Measured 2026-08-31: agy defeats --sandbox, a permissions deny-all, and a
    top-level disabledTools list -- arbitrary file read survives all three, and
    it exposes no tool-disable flag. Containment is its only qualifying path."""
    agy = llm_backends.BACKEND_ISOLATION["agy"]
    assert agy["tools_execution"] is llm_backends.OS_CONTAINED
    assert agy["tools_reach"] is llm_backends.OS_CONTAINED
    assert agy["context"] is llm_backends.OS_CONTAINED


def test_opencode_context_is_containment_dependent() -> None:
    """opencode denies tools via the adversary agent, but reads
    ~/.claude/CLAUDE.md globally with no flag to stop it (bisected 2026-08-31)."""
    assert (
        llm_backends.BACKEND_ISOLATION["opencode"]["context"]
        is llm_backends.OS_CONTAINED
    )


# ── the prompt binds to its flag, never trails the isolation flags ──────


# Vendors whose _base carries a prompt flag that consumes the next token as
# its value, verified against the vendors' own help output:
#   copilot: "-p, --prompt <text>  Execute a prompt in non-interactive mode"
#   agy:     "--print takes the next argument as its prompt value" (recorded
#            2026-08-31 in the descriptor comment)
# Deliberately absent: pi's "-p, --print" is a boolean MODE flag ("process
# prompt and exit") and its prompt trails as a positional -- the same token,
# opposite semantics, which is exactly why this is a per-vendor table and not
# a generic flag-name heuristic.
_VALUE_TAKING_PROMPT_FLAGS: dict[str, str] = {
    "copilot": "-p",
    "agy": "--print",
}


@pytest.mark.parametrize("backend", sorted(_VALUE_TAKING_PROMPT_FLAGS))
def test_value_taking_prompt_flag_binds_the_prompt(
    backend: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Regression (2026-09-02): copilot's -p/--prompt takes its text as the
    flag's VALUE, so the built argv must place the prompt immediately after
    it. The pre-fix _base was ["copilot", "-p", "--silent"], -p swallowed
    --silent as its value, and the bare trailing prompt was rejected with
    'Invalid command format'.

    Asserted on the BUILT ARGV, not on a successful call -- a call had been
    failing for every copilot review, and a check that merely confirms the
    flags are present passes against the broken order.
    """
    flag = _VALUE_TAKING_PROMPT_FLAGS[backend]
    base = llm_backends.BACKEND_ISOLATION[backend]["_base"]
    assert flag in base, (
        f"{backend}: {flag} no longer in _base -- re-verify the vendor flag "
        "semantics before dropping the prompt-binding contract"
    )

    spec = llm_backends.BACKEND_ISOLATION[backend]
    if any(
        spec[c] is llm_backends.OS_CONTAINED for c in llm_backends.ISOLATION_CLAUSES
    ):
        # A contained backend wraps the command under unshare; the probe is
        # a real subprocess the sandbox blocks, so stub the answer.
        monkeypatch.setattr(llm_backends, "containment_available", lambda: True)
    # opencode is a daemon backend; the ss probe is a real subprocess too.
    monkeypatch.setattr(llm_backends, "daemon_listening", lambda b: False)

    cmd = llm_backends.build_isolated_command(backend, "the prompt", model=None)

    assert cmd[cmd.index(flag) + 1] == "the prompt"
    assert cmd.count("the prompt") == 1, "prompt must not be duplicated"


@pytest.mark.parametrize("backend", sorted(llm_backends.BACKEND_ISOLATION))
def test_built_argv_contains_prompt_exactly_once(
    backend: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Every backend's built argv must carry the prompt text exactly once --
    a duplicated or missing prompt means the builder and the descriptor
    disagree about where the prompt goes."""
    spec = llm_backends.BACKEND_ISOLATION[backend]
    if any(
        spec[c] is llm_backends.OS_CONTAINED for c in llm_backends.ISOLATION_CLAUSES
    ):
        monkeypatch.setattr(llm_backends, "containment_available", lambda: True)
    # opencode is a daemon backend; the ss probe is a real subprocess too.
    monkeypatch.setattr(llm_backends, "daemon_listening", lambda b: False)

    cmd = llm_backends.build_isolated_command(backend, "the prompt", model=None)

    assert cmd.count("the prompt") == 1


# ── pi --provider must always be paired with --model ────────────────────────


@pytest.mark.parametrize("mode", ["text-only", "grounded"])
def test_pi_never_emits_provider_without_model(
    mode: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """pi's ``--provider`` flag requires ``--model`` (``pi --help``: "Provider
    to search for --model (requires --model)"). A no-model call must omit both
    flags so pi uses its configured default; a model call must carry the
    four-element ``--provider opencode-go --model <id>`` slice. Regression:
    ``--provider opencode-go`` baked into ``_base`` made every ``model=None`` pi
    call exit 1 with 'Error: --provider requires --model' (89% of pi calls)."""
    monkeypatch.setattr(llm_backends, "containment_available", lambda: True)

    def build(model: str | None) -> list[str]:
        kwargs: dict[str, object] = {}
        if mode == "grounded":
            kwargs["target_dir"] = Path("/tmp/x")
        return llm_backends.build_isolated_command(
            "pi", "p", model=model, mode=mode, **kwargs
        )

    # None and empty-string model: neither flag, in either mode.
    for model in (None, ""):
        cmd = build(model)
        assert "--provider" not in cmd, (mode, model)
        assert "--model" not in cmd, (mode, model)

    # A truthy model: the four-element provider/model slice, contiguous.
    cmd = build("glm-5.2")
    assert "--provider" in cmd and "--model" in cmd, (mode, "glm-5.2")
    i = cmd.index("--provider")
    assert cmd[i : i + 4] == ["--provider", "opencode-go", "--model", "glm-5.2"], (
        mode,
        "glm-5.2",
    )


# ── eligibility reporting ─────────────────────────────────────────────────


def test_eligibility_reports_reason_for_each_ineligible_backend(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(llm_backends, "containment_available", lambda: False)
    monkeypatch.setattr(
        llm_backends,
        "containment_preflight",
        lambda backend, mode="text-only", target_dir=None: None,
    )

    report = llm_backends.eligibility_report()

    for name, entry in report.items():
        assert "eligible" in entry, name
        if not entry["eligible"]:
            assert entry.get("reason"), f"{name} ineligible with no reason given"


def test_flagged_backends_declare_reach_moot_not_contained() -> None:
    """pi and copilot remove the tools outright, so there is no reach left to
    constrain. That must read as NOT_APPLICABLE, never as OS_CONTAINED --
    otherwise the builder would wrap them in a sandbox they do not need, and
    the descriptor would misdescribe why they are safe."""
    for name in ("pi", "copilot"):
        spec = llm_backends.BACKEND_ISOLATION[name]
        assert spec["tools_reach"] is llm_backends.NOT_APPLICABLE, name
        assert spec["tools_execution"] is not llm_backends.OS_CONTAINED, name


def test_not_applicable_does_not_trigger_containment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A NOT_APPLICABLE clause must not be mistaken for a containment
    requirement: a backend that needs no sandbox must build without one even on
    a host that cannot provide it."""
    spec = {c: llm_backends.NOT_APPLICABLE for c in llm_backends.ISOLATION_CLAUSES}
    spec["_base"] = ["fakebin"]
    monkeypatch.setitem(llm_backends.BACKEND_ISOLATION, "fake", spec)
    monkeypatch.setattr(llm_backends, "containment_available", lambda: False)

    cmd = llm_backends.build_isolated_command("fake", "p", model=None)
    assert cmd[0] == "fakebin"


# ── liveness is not capability ────────────────────────────────────────────


def test_fallback_moves_to_the_next_eligible_backend_on_a_hang(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A stall must not take the feature down. Exercised with a stubbed hanging
    backend rather than a real one: the opencode-go gateway stalls
    intermittently (~20-33%), so a live test of this would be flaky in exactly
    the way the fallback exists to absorb."""
    monkeypatch.setattr(llm_backends, "eligible_backends", lambda: ["alpha", "beta"])
    tried: list[str] = []

    def runner(backend: str) -> str:
        tried.append(backend)
        if backend == "alpha":
            raise llm_backends.BackendError("timed out after 120s — killed")
        return "critique text"

    backend, out = llm_backends.run_with_fallback(runner)

    assert tried == ["alpha", "beta"], "must try the next one, in priority order"
    assert (backend, out) == ("beta", "critique text")


def test_fallback_never_targets_an_ineligible_backend(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The whole point of separating the two failures: falling back must never
    reach a backend that failed the capability filter."""
    monkeypatch.setattr(llm_backends, "eligible_backends", lambda: ["alpha"])

    def runner(backend: str) -> str:
        raise llm_backends.BackendError("stalled")

    with pytest.raises(llm_backends.BackendError) as excinfo:
        llm_backends.run_with_fallback(runner)
    assert "all eligible backends failed" in str(excinfo.value)
    assert "alpha: stalled" in str(excinfo.value)


def test_no_eligible_backend_is_an_isolation_error_not_a_backend_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Nothing eligible is a capability failure and must be reported as one --
    conflating it with 'everything was tried and failed' would hide that the
    cause is an unmet contract, not a flaky gateway."""
    monkeypatch.setattr(llm_backends, "eligible_backends", list)
    # eligibility_report() is consulted to build the reason string, and it
    # probes containment with a real subprocess the conftest guard blocks.
    monkeypatch.setattr(llm_backends, "containment_available", lambda: False)
    monkeypatch.setattr(
        llm_backends,
        "containment_preflight",
        lambda backend, mode="text-only", target_dir=None: None,
    )

    with pytest.raises(llm_backends.IsolationError):
        llm_backends.run_with_fallback(lambda b: "unreachable")


# ── the contract is mode-aware (read reach re-appears in grounded mode) ────


def test_grounded_reach_is_containment_for_codex_pi_copilot() -> None:
    """Measured 2026-09-30: grounded codex (-s read-only -C dir) read a canary
    outside --dir, and pi/copilot grounded re-enable read tools too. Their
    text-only tools_reach stays NOT_APPLICABLE (no tools), but the grounded
    override must declare OS_CONTAINED — otherwise the grounded builder
    branches return early and skip the reach clause exactly as they did."""
    for name in ("codex", "pi", "copilot"):
        spec = llm_backends.BACKEND_ISOLATION[name]
        assert spec["tools_reach"] is llm_backends.NOT_APPLICABLE, name
        assert spec["_grounded"]["tools_reach"] is llm_backends.OS_CONTAINED, name


def test_grounded_builder_wraps_in_containment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A grounded codex/pi/copilot command whose read tools are back on must be
    wrapped in OS containment, never returned bare."""
    monkeypatch.setattr(llm_backends, "containment_available", lambda: True)
    for name in ("codex", "pi", "copilot"):
        cmd = llm_backends.build_isolated_command(
            name, "p", model=None, mode="grounded", target_dir=Path("/tmp/x")
        )
        assert cmd[0] == "unshare", name


def test_grounded_builder_refuses_when_containment_unavailable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A host without user namespaces cannot meet grounded read reach for
    codex/pi/copilot; the builder must refuse, not silently run uncontained."""
    monkeypatch.setattr(llm_backends, "containment_available", lambda: False)
    for name in ("codex", "pi", "copilot"):
        with pytest.raises(llm_backends.IsolationError):
            llm_backends.build_isolated_command(
                name, "p", model=None, mode="grounded", target_dir=Path("/tmp/x")
            )


def test_text_only_reach_stays_uncontained() -> None:
    """The text-only branches must keep their flag-based mechanisms and not
    gain containment: tools_reach is NOT_APPLICABLE there because there are no
    tools."""
    for name in ("codex", "pi", "copilot"):
        cmd = llm_backends.build_isolated_command(name, "p", model=None)
        assert cmd[0] != "unshare", name


def test_grounded_eligibility_reports_unavailable_on_uncontainable_host(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Per-mode eligibility: on a host without containment, codex/pi/copilot
    stay eligible for text-only but report as ineligible for grounded mode,
    with a reason naming the mode."""
    monkeypatch.setattr(llm_backends, "containment_available", lambda: False)
    monkeypatch.setattr(
        llm_backends,
        "containment_preflight",
        lambda backend, mode="text-only", target_dir=None: None,
    )
    monkeypatch.setattr(llm_backends.shutil, "which", lambda name: f"/usr/bin/{name}")
    grounded = llm_backends.eligibility_report(mode="grounded")
    text_only = llm_backends.eligibility_report(mode="text-only")
    for name in ("codex", "pi", "copilot"):
        assert text_only[name]["eligible"], name
        assert not grounded[name]["eligible"], name
        assert "grounded" in grounded[name]["reason"], name


def test_eligibility_report_types_missing_sandbox_cause(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An uncontainable host carries a typed cause; a bind failure does not."""
    for var in ("CODEX_HOME", "XDG_DATA_HOME", "XDG_STATE_HOME"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setattr(llm_backends, "containment_available", lambda: False)
    monkeypatch.setattr(llm_backends.shutil, "which", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr(llm_backends, "daemon_listening", lambda backend: False)
    report = llm_backends.eligibility_report(mode="grounded")
    for name in ("codex", "agy", "pi", "opencode", "copilot"):
        entry = report[name]
        assert not entry["eligible"], name
        assert entry.get("cause") is llm_backends.EligibilityCause.NO_SANDBOX, name

    monkeypatch.setattr(llm_backends, "containment_available", lambda: True)
    monkeypatch.setattr(
        llm_backends,
        "containment_preflight",
        lambda backend, mode="text-only", target_dir=None: (
            "bind failed" if backend == "agy" else None
        ),
    )
    bind = llm_backends.eligibility_report(mode="grounded")["agy"]
    assert not bind["eligible"]
    assert "bind failed" in str(bind["reason"])
    assert "cause" in bind and bind["cause"] is None


def test_uncontainable_host_still_runs_local_preflight_validation(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Skipping the unshare probe must not hide a malformed guard marker."""
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / ".guard-rails.json").write_text(
        json.dumps({"no_egress": "not a list"}), encoding="utf-8"
    )
    target = repo / "sub"
    target.mkdir()
    for var in ("CODEX_HOME", "XDG_DATA_HOME", "XDG_STATE_HOME"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setattr(llm_backends, "containment_available", lambda: False)
    monkeypatch.setattr(llm_backends.shutil, "which", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr(llm_backends, "daemon_listening", lambda backend: False)
    monkeypatch.setattr(
        llm_backends.cli_common,
        "run_git",
        lambda args, cwd=None: Mock(returncode=0, stdout=str(repo)),
    )
    entry = llm_backends.eligibility_report(mode="grounded", target_dir=target)[
        "codex"
    ]
    assert not entry["eligible"]
    assert ".guard-rails.json" in str(entry["reason"])
    assert "cause" in entry and entry["cause"] is None

    # A failed repository lookup with a marker present is not a clean check.
    monkeypatch.setattr(llm_backends.cli_common, "run_git", lambda args, cwd=None: None)
    entry = llm_backends.eligibility_report(mode="grounded", target_dir=target)[
        "codex"
    ]
    assert not entry["eligible"]
    assert "could not run git" in str(entry["reason"])
    assert str(repo / ".guard-rails.json") in str(entry["reason"])
    assert "cause" in entry and entry["cause"] is None


# ── codex shadow home: the global instruction files have no codex flag ─────


def test_codex_context_is_project_flag_plus_shadow_home() -> None:
    """codex's context clause is the project-doc flag plus a shadow CODEX_HOME
    for the global instruction files, which no codex flag drops."""
    codex = llm_backends.BACKEND_ISOLATION["codex"]
    assert codex["context"] == ["-c", "project_doc_max_bytes=0"]
    assert codex["_shadow_home"] == {
        "env": "CODEX_HOME",
        "default": ".codex",
        "keep": ["auth.json"],
    }


def test_codex_shadow_home_runs_both_modes_through_the_shim(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A descriptor carrying ``_shadow_home`` must produce an argv that runs
    through the shim in every mode — text-only and grounded — so the global
    instruction files are dropped wherever codex runs."""
    monkeypatch.setattr(llm_backends, "containment_available", lambda: True)
    monkeypatch.setattr(llm_backends.shutil, "which", lambda b: None)
    monkeypatch.setattr(llm_backends, "daemon_listening", lambda b: False)
    for mode in ("text-only", "grounded"):
        kwargs: dict[str, object] = {}
        if mode == "grounded":
            kwargs["target_dir"] = Path("/tmp/x")
        cmd = llm_backends.build_isolated_command(
            "codex", "p", model=None, mode=mode, **kwargs
        )
        assert llm_backends._CODEX_HOME_SHIM in cmd, mode
        assert any(a.startswith("SO_SHIM_TMP=") for a in cmd), mode


@pytest.mark.parametrize("backend", ["codex", "pi", "copilot"])
def test_grounded_argv_carries_context_and_templates_flags(
    backend: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The grounded builder branches must not drift from the descriptor's
    context/templates mechanisms (codex grounded once silently lacked
    --ignore-rules/--ignore-user-config)."""
    monkeypatch.setattr(llm_backends, "containment_available", lambda: True)
    monkeypatch.setattr(llm_backends.shutil, "which", lambda b: None)
    monkeypatch.setattr(llm_backends, "daemon_listening", lambda b: False)
    spec = llm_backends.BACKEND_ISOLATION[backend]
    cmd = llm_backends.build_isolated_command(
        backend, "p", model=None, mode="grounded", target_dir=Path("/tmp/x")
    )
    for clause in ("context", "templates"):
        mechanism = spec[clause]
        assert not (
            mechanism is llm_backends.OS_CONTAINED
            or mechanism is llm_backends.NOT_APPLICABLE
        ), f"{backend} {clause} is not a flag list"
        for flag in mechanism:
            assert flag in cmd, f"{backend} grounded argv missing {flag} ({clause})"


def test_grounded_eligibility_refuses_codex_home_containment_cannot_expose(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """codex grounded is unbuildable when its auth.json path cannot be exposed
    (whitespace here; /tmp under containment too). The eligibility report must
    reflect that, so the fallback skips codex rather than selecting it and then
    failing to build the command."""
    monkeypatch.setattr(llm_backends, "containment_available", lambda: True)
    monkeypatch.setattr(
        llm_backends,
        "containment_preflight",
        lambda backend, mode="text-only", target_dir=None: None,
    )
    monkeypatch.setattr(llm_backends, "daemon_listening", lambda b: False)
    monkeypatch.setattr(llm_backends.shutil, "which", lambda name: f"/usr/bin/{name}")
    home = tmp_path / "home"
    codex_home = home / "Codex Home"
    codex_home.mkdir(parents=True)
    (codex_home / "auth.json").write_text("{}")
    monkeypatch.setattr(
        llm_backends.os.path, "expanduser", lambda p: p.replace("~", str(home))
    )
    monkeypatch.setenv("CODEX_HOME", str(codex_home))
    report = llm_backends.eligibility_report(mode="grounded")
    assert not report["codex"]["eligible"]
    assert "whitespace" in report["codex"]["reason"]


def test_codex_keyring_credential_store_is_refused_and_ineligible(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The shadow home cannot preserve codex's keyring credential store
    (config.toml is dropped and CODEX_HOME changes, which keyring derives its
    lookup key from), so codex must refuse at build time and read as ineligible
    in the report — otherwise the fallback selects it and then fails to build."""
    home = tmp_path / "home"
    (home / ".codex").mkdir(parents=True)
    (home / ".codex" / "config.toml").write_text(
        'cli_auth_credentials_store = "keyring"\n'
    )
    monkeypatch.setattr(
        llm_backends.os.path, "expanduser", lambda p: p.replace("~", str(home))
    )
    monkeypatch.setattr(llm_backends.shutil, "which", lambda b: f"/usr/bin/{b}")
    monkeypatch.setattr(llm_backends, "containment_available", lambda: True)
    monkeypatch.setattr(
        llm_backends,
        "containment_preflight",
        lambda backend, mode="text-only", target_dir=None: None,
    )
    monkeypatch.setattr(llm_backends, "daemon_listening", lambda b: False)
    with pytest.raises(llm_backends.IsolationError) as excinfo:
        llm_backends.build_isolated_command("codex", "p", model=None, mode="text-only")
    assert "keyring" in str(excinfo.value)
    report = llm_backends.eligibility_report(mode="text-only")
    assert not report["codex"]["eligible"]
    assert "keyring" in report["codex"]["reason"]
