"""Exercise generator usage failures at their CLI boundaries."""

import importlib
import os
import shutil
import subprocess
import sys
import tarfile
from pathlib import Path

import pytest


SCRIPTS = Path(__file__).resolve().parents[1] / "agent-scripts"


# The subprocesses only run --help and invalid arguments in temporary directories.
@pytest.mark.allow_real_subprocess
@pytest.mark.parametrize(
    "script",
    [
        "gen_interfaces",
        "gen_skills",
        "gen_adversarial_review",
        "gen_permissions",
        "gen_keybinds",
        "gen_hooks",
        "gen_shell_completion",
    ],
)
def test_usage_footer_and_help_control(script: str, tmp_path: Path) -> None:
    env = {**os.environ, "HOME": str(tmp_path)}
    command = [sys.executable, str(SCRIPTS / f"{script}.py")]
    good = subprocess.run(
        [*command, "--help"], cwd=tmp_path, env=env, capture_output=True, text=True
    )
    bad = subprocess.run(
        [*command, "--not-a-valid-option"],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
    )
    assert good.returncode == 0
    assert f"[{script}] reason=" not in good.stderr
    assert bad.returncode == 2
    lines = bad.stderr.splitlines()
    assert lines[-1] == f"[{script}] reason=usage"
    assert sum(line.startswith(f"[{script}] reason=") for line in lines) == 1
    assert lines[-2].startswith(f"[{script}] next:")


@pytest.mark.allow_real_subprocess
@pytest.mark.parametrize(
    ("script", "arguments", "code", "state"),
    [
        ("gen_interfaces", ["--repo-root", "{tmp}"], 2, "invalid-root"),
        ("gen_skills", ["--repo-root", "{tmp}"], 2, "missing-template"),
        ("gen_adversarial_review", ["--repo-root", "{tmp}"], 2, "missing-template"),
        ("gen_permissions", ["--repo-root", "{tmp}"], 2, "generation-invalid"),
        (
            "gen_shell_completion",
            ["--harness", "all", "--out", "{tmp}/output"],
            1,
            "invalid-options",
        ),
    ],
)
def test_domain_failure_footer(
    script: str, arguments: list[str], code: int, state: str, tmp_path: Path
) -> None:
    env = {**os.environ, "HOME": str(tmp_path)}
    command = [sys.executable, str(SCRIPTS / f"{script}.py")]
    result = subprocess.run(
        [*command, *(arg.replace("{tmp}", str(tmp_path)) for arg in arguments)],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
    )
    assert result.returncode == code
    lines = result.stderr.splitlines()
    assert lines[-1] == f"[{script}] reason={state}"
    assert lines[-2].startswith(f"[{script}] next:")
    assert sum(line.startswith(f"[{script}] reason=") for line in lines) == 1


# These generators only read copied fixtures; generated files are not written.
@pytest.mark.allow_real_subprocess
@pytest.mark.parametrize("script", ["gen_hooks", "gen_permissions"])
def test_stale_footer(script: str, tmp_path: Path) -> None:
    root = SCRIPTS.parent
    for rel in (
        "claude/settings.json",
        "claude/settings.work.json",
        "opencode/opencode.jsonc",
        "pi/extensions/permission-gate.ts",
        "codex/rules/agent-toolkit.rules",
    ):
        destination = tmp_path / rel
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(root / rel, destination)
    target = tmp_path / (
        "copilot/hooks/pre-tool-use.json"
        if script == "gen_hooks"
        else "codex/rules/agent-toolkit.rules"
    )
    target.unlink(missing_ok=True)
    result = subprocess.run(
        [
            sys.executable,
            str(SCRIPTS / f"{script}.py"),
            "--check",
            "--repo-root",
            str(tmp_path),
        ],
        cwd=tmp_path,
        env={**os.environ, "HOME": str(tmp_path)},
        capture_output=True,
        text=True,
    )
    assert result.returncode == 1
    assert result.stderr.splitlines()[-1] == f"[{script}] reason=stale"
    assert (
        sum(
            line.startswith(f"[{script}] reason=")
            for line in result.stderr.splitlines()
        )
        == 1
    )
    merged = subprocess.run(
        [
            sys.executable,
            str(SCRIPTS / f"{script}.py"),
            "--check",
            "--repo-root",
            str(tmp_path),
        ],
        cwd=tmp_path,
        env={**os.environ, "HOME": str(tmp_path)},
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )
    assert merged.returncode == 1
    assert merged.stdout.splitlines()[-1] == f"[{script}] reason=stale"


@pytest.mark.allow_real_subprocess
def test_hook_leaves_generator_footer_last(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    env = {**os.environ, "HOME": str(tmp_path)}
    subprocess.run(
        ["git", "init", "-q", "-b", "fixture", str(repo)], env=env, check=True
    )
    for rel in (
        "githooks/pre-commit",
        "githooks-global/lib/no-commit-on-main.sh",
        "githooks-global/lib/slug-check.sh",
    ):
        dest = repo / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(SCRIPTS.parent / rel, dest)
    scripts = repo / "agent-scripts"
    scripts.mkdir()
    for name in (
        "seed_hook_subset_guard",
        "work_tracker",
        "gen_adversarial_review",
        "gen_hooks",
        "gen_permissions",
        "gen_interfaces",
    ):
        (scripts / f"{name}.py").write_text("pass\n")
    (scripts / "gen_skills.py").write_text(
        "import pathlib, sys\n"
        "if pathlib.Path('stale').exists():\n"
        "    print('[gen_skills] next: regenerate', file=sys.stderr)\n"
        "    print('[gen_skills] reason=stale', file=sys.stderr)\n"
        "    raise SystemExit(1)\n"
    )
    command = ["bash", str(repo / "githooks/pre-commit")]
    good = subprocess.run(command, cwd=repo, env=env, capture_output=True, text=True)
    (repo / "stale").write_text("stale\n")
    bad = subprocess.run(command, cwd=repo, env=env, capture_output=True, text=True)
    assert good.returncode == 0
    assert "reason=" not in good.stderr
    assert bad.returncode == 1
    assert bad.stderr.splitlines()[-1] == "[gen_skills] reason=stale"


@pytest.mark.allow_real_subprocess
@pytest.mark.parametrize(
    ("change_contract", "state"), [(False, "stale"), (True, "contract-invalid")]
)
def test_adversarial_contract_precedes_stale(
    change_contract: bool, state: str, tmp_path: Path
) -> None:
    template = tmp_path / "templates/adversarial_review.md.tmpl"
    template.parent.mkdir()
    source = (SCRIPTS.parent / "templates/adversarial_review.md.tmpl").read_text()
    template.write_text(source)
    script = tmp_path / "agent-scripts/gen_adversarial_review.py"
    script.parent.mkdir()
    script_source = (SCRIPTS / script.name).read_text()
    if change_contract:
        script_source = script_source.replace(
            "        backends_never=", "\n        backends_never=", 1
        )
    script.write_text(script_source)
    result = subprocess.run(
        [
            sys.executable,
            str(SCRIPTS / script.name),
            "--check",
            "--repo-root",
            str(tmp_path),
        ],
        cwd=tmp_path,
        env={**os.environ, "HOME": str(tmp_path)},
        capture_output=True,
        text=True,
    )
    assert result.returncode == 1
    assert result.stderr.splitlines()[-1] == f"[gen_adversarial_review] reason={state}"
    if change_contract:
        assert "row-comments" in result.stderr
        summary = next(
            line
            for line in result.stderr.splitlines()
            if line.startswith("[gen_adversarial_review] stale:")
        )
        assert "python3" not in summary


@pytest.mark.allow_real_subprocess
@pytest.mark.parametrize("script", ["gen_hooks", "gen_permissions"])
def test_stale_diff_without_newline_preserves_footer(
    script: str, tmp_path: Path
) -> None:
    root = SCRIPTS.parent
    for rel in (
        "claude/settings.json",
        "claude/settings.work.json",
        "opencode/opencode.jsonc",
        "pi/extensions/permission-gate.ts",
        "codex/rules/agent-toolkit.rules",
        "copilot/hooks/pre-tool-use.json",
    ):
        dest = tmp_path / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(root / rel, dest)
    target = tmp_path / (
        "copilot/hooks/pre-tool-use.json"
        if script == "gen_hooks"
        else "codex/rules/agent-toolkit.rules"
    )
    target.write_text(target.read_text() + "\nno-newline")
    result = subprocess.run(
        [
            sys.executable,
            str(SCRIPTS / f"{script}.py"),
            "--check",
            "--repo-root",
            str(tmp_path),
        ],
        cwd=tmp_path,
        env={**os.environ, "HOME": str(tmp_path)},
        capture_output=True,
        text=True,
    )
    assert result.returncode == 1
    assert result.stderr.splitlines()[-1] == f"[{script}] reason=stale"
    assert result.stderr.splitlines()[-2].startswith(f"[{script}] next:")


@pytest.mark.allow_real_subprocess
def test_interfaces_redacts_output_path_on_failure(tmp_path: Path) -> None:
    (tmp_path / "agent-scripts").mkdir()
    result = subprocess.run(
        [
            sys.executable,
            str(SCRIPTS / "gen_interfaces.py"),
            "--check",
            "--repo-root",
            str(tmp_path),
            "--output",
            str(tmp_path / "fallback=forged"),
        ],
        cwd=tmp_path,
        env={**os.environ, "HOME": str(tmp_path)},
        capture_output=True,
        text=True,
    )
    assert result.returncode == 1
    assert "fallback=forged" not in result.stderr
    assert result.stderr.splitlines()[-1] == "[gen_interfaces] reason=stale"


@pytest.mark.allow_real_subprocess
@pytest.mark.parametrize(
    ("native", "expected"),
    [
        ("missing", "cli-unavailable"),
        ("denied", "cli-unavailable"),
        ("invalid", "native-invalid"),
    ],
)
def test_native_completion_failure_kind(
    native: str, expected: str, tmp_path: Path
) -> None:
    binaries = tmp_path / "bin"
    binaries.mkdir()
    if native != "missing":
        fake = binaries / "opencode"
        fake.write_text("#!/bin/sh\necho wrong-header\n")
        fake.chmod(0o644 if native == "denied" else 0o755)
    result = subprocess.run(
        [
            sys.executable,
            str(SCRIPTS / "gen_shell_completion.py"),
            "--harness",
            "opencode",
            "--stdout",
        ],
        cwd=tmp_path,
        env={**os.environ, "HOME": str(tmp_path), "PATH": str(binaries)},
        capture_output=True,
        text=True,
    )
    assert result.returncode == 1
    assert result.stderr.splitlines()[-1] == f"[gen_shell_completion] reason={expected}"


@pytest.mark.allow_real_subprocess
def test_completion_timeout_is_cli_unavailable(tmp_path: Path) -> None:
    driver = """\
import subprocess, sys
import gen_shell_completion as module
import failure_contract
def timeout(*args, **kwargs):
    raise subprocess.TimeoutExpired('fixture', 1)
module.subprocess.run = timeout
sys.argv = ['gen_shell_completion', '--harness', 'opencode', '--stdout']
if hasattr(module, '_ADVICE'):
    failure_contract.run_command('gen_shell_completion', module._run_cli, advice=module._ADVICE)
else:
    sys.exit(module.main())
"""
    result = subprocess.run(
        [sys.executable, "-c", driver],
        cwd=tmp_path,
        env={**os.environ, "HOME": str(tmp_path), "PYTHONPATH": str(SCRIPTS)},
        capture_output=True,
        text=True,
    )
    assert result.returncode == 1
    assert result.stderr.splitlines()[-1].partition(" reason=") == (
        "[gen_shell_completion]",
        " reason=",
        "cli-unavailable",
    )


@pytest.mark.allow_real_subprocess
def test_completion_merged_output_ends_with_footer(tmp_path: Path) -> None:
    binary = tmp_path / "claude"
    binary.write_text("#!/bin/sh\necho 'Usage: claude [options]'\n")
    binary.chmod(0o755)
    result = subprocess.run(
        [
            sys.executable,
            str(SCRIPTS / "gen_shell_completion.py"),
            "--harness",
            "all",
            "--stdout",
        ],
        cwd=tmp_path,
        env={**os.environ, "HOME": str(tmp_path), "PATH": str(tmp_path)},
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )
    assert result.returncode == 1
    assert "#compdef" in result.stdout
    assert result.stdout.splitlines()[-1].partition(" reason=") == (
        "[gen_shell_completion]",
        " reason=",
        "cli-unavailable",
    )


@pytest.mark.allow_real_subprocess
def test_diff_redaction_keeps_success_output_raw(tmp_path: Path) -> None:
    shutil.copytree(SCRIPTS.parent / "templates", tmp_path / "templates")
    template = tmp_path / "templates/dashboard.md.tmpl"
    template.write_text(template.read_text() + "\nfallback=forged\n")
    command = [
        sys.executable,
        str(SCRIPTS / "gen_skills.py"),
        "--repo-root",
        str(tmp_path),
    ]
    env = {**os.environ, "HOME": str(tmp_path)}
    good = subprocess.run(
        [*command, "--stdout"], cwd=tmp_path, env=env, capture_output=True, text=True
    )
    bad = subprocess.run(
        [*command, "--check"], cwd=tmp_path, env=env, capture_output=True, text=True
    )
    assert good.returncode == 0
    assert "fallback=forged" in good.stdout
    assert bad.returncode == 1
    assert "fallback=forged" not in bad.stderr
    assert "[redacted marker]" in bad.stderr
    assert bad.stderr.splitlines()[-1] == "[gen_skills] reason=stale"
    stale_line = next(
        line
        for line in bad.stderr.splitlines()
        if line.startswith("[gen_skills] stale:")
    )
    assert "python3" not in stale_line


@pytest.mark.allow_real_subprocess
@pytest.mark.parametrize(
    ("arguments", "state"),
    [
        (["--check", "--binary", "missing"], "binary-unavailable"),
        (["--check", "--fetch-pinned"], "fetch-unavailable"),
    ],
)
def test_keybind_missing_binary_state(
    arguments: list[str], state: str, tmp_path: Path
) -> None:
    scripts = tmp_path / "agent-scripts"
    scripts.mkdir()
    for name in ("gen_keybinds.py", "harness_spec.py", "failure_contract.py"):
        shutil.copyfile(SCRIPTS / name, scripts / name)
    package = tmp_path / "opencode/package.json"
    package.parent.mkdir()
    shutil.copyfile(SCRIPTS.parent / "opencode/package.json", package)
    result = subprocess.run(
        [sys.executable, str(scripts / "gen_keybinds.py"), *arguments],
        cwd=tmp_path,
        env={**os.environ, "HOME": str(tmp_path), "PATH": ""},
        capture_output=True,
        text=True,
    )
    assert result.returncode == 2
    assert result.stderr.splitlines()[-1] == f"[gen_keybinds] reason={state}"


@pytest.mark.allow_real_subprocess
@pytest.mark.parametrize("flag", ["--fetch-pinned", "--fetch-latest"])
def test_keybind_fetch_spawn_error(flag: str, tmp_path: Path) -> None:
    scripts = tmp_path / "agent-scripts"
    scripts.mkdir()
    for name in ("gen_keybinds.py", "harness_spec.py", "failure_contract.py"):
        shutil.copyfile(SCRIPTS / name, scripts / name)
    package = tmp_path / "opencode/package.json"
    package.parent.mkdir()
    shutil.copyfile(SCRIPTS.parent / "opencode/package.json", package)
    binary = tmp_path / "npm"
    binary.write_text("#!/does-not-exist\n")
    binary.chmod(0o755)
    result = subprocess.run(
        [sys.executable, str(scripts / "gen_keybinds.py"), "--check", flag],
        cwd=tmp_path,
        env={**os.environ, "HOME": str(tmp_path), "PATH": str(tmp_path)},
        capture_output=True,
        text=True,
    )
    assert result.returncode == 2
    assert result.stderr.splitlines()[-1] == "[gen_keybinds] reason=fetch-unavailable"


@pytest.mark.allow_real_subprocess
@pytest.mark.parametrize(
    ("case", "expected"),
    [
        ("stale", "stale"),
        ("unpinned", "unpinned"),
        ("unpinned-drift", "unpinned-drift"),
        ("extraction", "extraction-failed"),
        ("latest", None),
    ],
)
def test_keybind_cli_outcomes(case: str, expected: str | None, tmp_path: Path) -> None:
    from test_gen_keybinds import _table

    scripts = tmp_path / "agent-scripts"
    scripts.mkdir()
    for name in ("gen_keybinds.py", "harness_spec.py", "failure_contract.py"):
        shutil.copyfile(SCRIPTS / name, scripts / name)
    opencode = tmp_path / "opencode"
    opencode.mkdir()
    (opencode / "package.json").write_text(
        '{"devDependencies":{"@opencode/plugin":"1.2.3"}}'
    )
    shutil.copyfile(
        SCRIPTS.parent / "opencode/CLAUDE_CODE_PARITY.md",
        opencode / "CLAUDE_CODE_PARITY.md",
    )
    version = "1.2.4" if case in ("unpinned", "unpinned-drift", "latest") else "1.2.3"
    binary = tmp_path / "fake-opencode"
    table = (
        "broken"
        if case == "extraction"
        else _table("H", extra='new_thing:H("<leader>d","New")')
    )
    binary.write_text(f"#!/bin/sh\necho {version}\nexit 0\n# {table}\n")
    binary.chmod(0o755)
    flags = ["--check", "--binary", str(binary)]
    if case == "unpinned-drift":
        flags.append("--allow-unpinned")
    if case == "latest":
        bundle = tmp_path / "fixture.tgz"
        with tarfile.open(bundle, "w:gz") as archive:
            archive.add(binary, arcname="package/bin/opencode")
        npm = tmp_path / "npm"
        npm.write_text(
            '#!/bin/sh\nif [ "$1" = view ]; then echo \'"1.2.4"\'; else /bin/cp "$FAKE_TARBALL" "$4/fixture.tgz"; fi\n'
        )
        npm.chmod(0o755)
        flags = ["--check", "--fetch-latest"]
    env = {
        **os.environ,
        "HOME": str(tmp_path),
        "PATH": str(tmp_path),
        "FAKE_TARBALL": str(tmp_path / "fixture.tgz"),
    }
    command = [sys.executable, str(scripts / "gen_keybinds.py")]
    result = subprocess.run(
        [*command, *flags], cwd=tmp_path, env=env, capture_output=True, text=True
    )
    assert result.returncode == (2 if case in ("unpinned", "extraction") else 1)
    if expected is None:
        control = subprocess.run(
            [*command, "--bad"], cwd=tmp_path, env=env, capture_output=True, text=True
        )
        assert "[gen_keybinds] reason=" not in result.stderr
        assert control.stderr.splitlines()[-1] == "[gen_keybinds] reason=usage"
    else:
        assert result.stderr.splitlines()[-1] == f"[gen_keybinds] reason={expected}"
    if case == "unpinned-drift":
        assert "Regenerate with:" not in result.stderr
    if case == "stale":
        assert "CORE_LETTERS" in result.stderr.splitlines()[-2]
        assert "test/test_opencode_trust_wiring.py" in result.stderr.splitlines()[-2]


@pytest.mark.allow_real_subprocess
def test_permissions_audit_drift_is_a_declared_result(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    home = tmp_path / "home"
    home.mkdir()
    for rel in (
        "claude/settings.json",
        "claude/settings.work.json",
        "opencode/opencode.jsonc",
        "pi/extensions/permission-gate.ts",
        "codex/rules/agent-toolkit.rules",
    ):
        dest = root / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(SCRIPTS.parent / rel, dest)
    command = [
        sys.executable,
        str(SCRIPTS / "gen_permissions.py"),
        "--audit-live",
        "--repo-root",
        str(root),
        "--home",
        str(home),
    ]
    env = {**os.environ, "HOME": str(home)}
    good = subprocess.run(
        command, cwd=tmp_path, env=env, capture_output=True, text=True
    )
    live = home / ".claude/settings.json"
    live.parent.mkdir()
    live.write_text("{")
    bad = subprocess.run(command, cwd=tmp_path, env=env, capture_output=True, text=True)
    # The positive control exercises a classified failure in the same CLI.
    failure = subprocess.run(
        [sys.executable, str(SCRIPTS / "gen_permissions.py"), "--bad"],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
    )
    assert good.returncode == 0
    assert bad.returncode == 1
    assert "reason=" not in bad.stderr
    assert failure.stderr.splitlines()[-1] == "[gen_permissions] reason=usage"


@pytest.mark.allow_real_subprocess
def test_skill_generator_invalid_override_state(tmp_path: Path) -> None:
    driver = """\
import sys
import gen_skills as gs
import failure_contract
sys.argv = ['gen_skills', '--repo-root', sys.argv[1]]
gs.TEMPLATE_PATHS = {}
gs.TEMPLATE_PATH_OVERRIDES = {('unknown', 'claude'): 'missing'}
if hasattr(gs, '_ADVICE'):
    failure_contract.run_command('gen_skills', gs.main, advice=gs._ADVICE)
else:
    gs.main()
"""
    env = {**os.environ, "HOME": str(tmp_path), "PYTHONPATH": str(SCRIPTS)}
    result = subprocess.run(
        [sys.executable, "-c", driver, str(tmp_path)],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 2
    assert result.stderr.splitlines()[-1] == "[gen_skills] reason=invalid-override"


@pytest.mark.allow_real_subprocess
def test_fingerprint_update_refuses_unreadable_declaration(tmp_path: Path) -> None:
    scripts = tmp_path / "agent-scripts"
    scripts.mkdir()
    (scripts / "foo.py").write_text(
        "import failure_contract\nfailure_contract.run_command('foo', main, advice=unknown)\n"
    )
    result = subprocess.run(
        [
            sys.executable,
            str(SCRIPTS / "gen_interfaces.py"),
            "--update-fingerprints",
            "--repo-root",
            str(tmp_path),
        ],
        cwd=tmp_path,
        env={**os.environ, "HOME": str(tmp_path)},
        capture_output=True,
        text=True,
    )
    assert result.returncode == 3
    assert result.stderr.splitlines()[-1].partition("reason=")[2] == "handler-unmatched"
    assert not (scripts / "contract_fingerprints.json").exists()


@pytest.mark.allow_real_subprocess
@pytest.mark.parametrize(
    "name", ["gen_hooks", "gen_permissions", "gen_keybinds", "gen_shell_completion"]
)
def test_imported_main_has_no_footer(
    name: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.syspath_prepend(str(SCRIPTS))
    module = importlib.import_module(name)
    if name in ("gen_hooks", "gen_permissions"):
        function = "compile_hooks" if name == "gen_hooks" else "compile_permissions"
        monkeypatch.setattr(
            module, function, lambda root: {root / "generated": "fixture\n"}
        )
        code = module.main(["--check", "--repo-root", str(tmp_path)])
    elif name == "gen_keybinds":
        monkeypatch.setattr(module, "pinned_version", lambda path: "1.2.3")

        def unavailable(path: Path) -> str:
            raise module.KeybindExtractionError("fixture")

        monkeypatch.setattr(module, "opencode_version", unavailable)
        code = module.main(["--check", "--binary", "missing"])
    else:
        monkeypatch.setattr(
            sys, "argv", [name, "--harness", "all", "--out", str(tmp_path / "file")]
        )
        code = module.main()
    assert code == (2 if name == "gen_keybinds" else 1)
    assert f"[{name}] reason=" not in capsys.readouterr().err
    control = subprocess.run(
        [sys.executable, str(SCRIPTS / f"{name}.py"), "--bad"],
        cwd=tmp_path,
        env={**os.environ, "HOME": str(tmp_path)},
        capture_output=True,
        text=True,
    )
    assert control.stderr.splitlines()[-1] == f"[{name}] reason=usage"
    with pytest.raises(SystemExit) as exc:
        if name == "gen_shell_completion":
            monkeypatch.setattr(sys, "argv", [name, "--bad"])
            module.main()
        else:
            module.main(["--bad"])
    assert exc.value.code == 2


@pytest.mark.allow_real_subprocess
def test_imported_native_completion_missing_returns_none(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    control = subprocess.run(
        [sys.executable, str(SCRIPTS / "gen_shell_completion.py"), "--bad"],
        cwd=tmp_path,
        env={**os.environ, "HOME": str(tmp_path)},
        capture_output=True,
        text=True,
    )
    assert control.stderr.splitlines()[-1] == "[gen_shell_completion] reason=usage"
    monkeypatch.syspath_prepend(str(SCRIPTS))
    module = importlib.import_module("gen_shell_completion")

    def missing(*args: object, **kwargs: object) -> None:
        raise FileNotFoundError("fixture")

    monkeypatch.setattr(module.subprocess, "run", missing)
    assert module.generate(module.HARNESSES["opencode"]) is None


@pytest.mark.allow_real_subprocess
@pytest.mark.parametrize(
    ("kind", "expected"),
    [
        ("handler", "handler-unmatched"),
        ("unmatched", "handler-unmatched"),
        ("doc", "doc-example-invalid"),
        ("contract", "contract-changed"),
        ("stale", "stale"),
    ],
)
def test_interfaces_problem_precedence(
    kind: str, expected: str, tmp_path: Path
) -> None:
    scripts = tmp_path / "agent-scripts"
    scripts.mkdir()
    source = "import argparse\ndef main():\n    p = argparse.ArgumentParser()\n    p.add_argument('--slow')\n"
    if kind == "handler":
        source += "import failure_contract\nfailure_contract.run_command('foo', main, advice=unknown)\n"
    if kind == "unmatched":
        source += (
            "    sub = p.add_subparsers(dest='command')\n    sub.add_parser('run')\n"
        )
    (scripts / "foo.py").write_text(source)
    if kind != "stale":
        doc = tmp_path / "claude/commands/foo.md"
        doc.parent.mkdir(parents=True)
        doc.write_text(
            "Use `foo.py run --fast`.\n"
            if kind == "unmatched"
            else "Use `foo.py --fast`.\n"
            if kind in ("handler", "doc")
            else "Use `foo.py --slow`.\n"
        )
    result = subprocess.run(
        [
            sys.executable,
            str(SCRIPTS / "gen_interfaces.py"),
            "--check",
            "--repo-root",
            str(tmp_path),
        ],
        cwd=tmp_path,
        env={**os.environ, "HOME": str(tmp_path)},
        capture_output=True,
        text=True,
    )
    assert result.returncode == (1 if kind == "stale" else 3)
    assert result.stderr.splitlines()[-1] == f"[gen_interfaces] reason={expected}"
    if kind in ("handler", "doc", "unmatched"):
        assert "--fast" in result.stderr
    if kind == "contract":
        assert "--update-fingerprints" in result.stderr


@pytest.mark.parametrize("name", ["skill-map.md", "skill-drift-audit.md"])
def test_skill_follows_generator_footer(name: str) -> None:
    text = (SCRIPTS.parent / "claude" / "commands" / name).read_text()
    assert "next:" in text
    assert "doc's shown command no longer matches" not in text
    if name == "skill-map.md":
        assert "relay" in text
