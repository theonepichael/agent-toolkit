# Architecture: System Overview & Lifecycle Flows

This document provides a comprehensive architectural map of the **Agent Toolkit**,
its cross-harness abstractions, core components, and primary lifecycle workflows.

---

## 1. System Overview & Core Principles

Agent Toolkit provides a unified, cross-platform harness environment for AI-assisted
engineering across six supported harnesses:
- **Claude Code** (Anthropic)
- **GitHub Copilot CLI** (GitHub)
- **OpenCode** (Local / Multi-provider TUI)
- **Google Antigravity (AGY)** (Google DeepMind)
- **Pi** (Lightweight extensible terminal assistant)
- **Codex CLI** (OpenAI)

### Key Architectural Principles

1. **Active Parity Across Harnesses**: Standardized skills and commands behave identically across all six harnesses, maintained by automated generators rather than manual per-harness duplication (see [AGENTS.md](../../AGENTS.md)'s "Harness maintenance tiers").
2. **Progressive Disclosure**: Information is tiered to preserve context budgets (Tier 1 Root Index, Tier 2 Directory Instructions & Hazards, Tier 3 Task Skills & Prompts; see [progressive-disclosure-rubric.md](progressive-disclosure-rubric.md)).
3. **Worktree-First Isolation**: All non-trivial code modifications run in dedicated git worktrees, preventing branch contamination, stale dependency clashes, and concurrent agent collisions on `main`.
4. **Deterministic Pre-Tool Guard Rails**: Active task checkouts and sensitive git operations are protected by harness-level pre-tool hooks (`guard_rails.py`) and repository pre-commit hooks.

---

## 2. Component Map & Directory Layout

The repository is structured into distinct functional layers:

```
┌────────────────────────────────────────────────────────────────────────┐
│                          User & Harness Layer                          │
│  Claude Code  │  Copilot CLI  │  OpenCode  │  AGY  │  Pi  │  Codex CLI │
└───────┬──────────────┬──────────────┬─────────┬───────┬──────────┬─────┘
        │              │              │         │       │          │
┌───────▼──────────────▼──────────────▼─────────▼───────▼──────────▼─────┐
│                 Generated Skills & Harness Adapters                    │
│   claude/   │   copilot/   │   opencode/   │  agy/  │ pi/ │ codex/   │
└──────────────────────────────────┬─────────────────────────────────────┘
                                   │
┌──────────────────────────────────▼─────────────────────────────────────┐
│                         Core Backend Scripts                           │
│  work_tracker.py │  grill.py  │  adversarial_review.py │  guidance_audit   │
└───────┬──────────────────────────┬───────────────────────────┬─────────┘
        │                          │                           │
┌───────▼──────────┐      ┌────────▼─────────┐        ┌────────▼─────────┐
│ State & Backlog  │      │ Git & Worktrees  │        │ Remote / Bridge  │
│  backlog store   │      │  guard_rails.py  │        │   herdr_remote/  │
│  grill data/logs │      │  githooks/       │        │   (Web PWA/SSE)  │
└──────────────────┘      └──────────────────┘        └──────────────────┘
```

### Directory Roles

- **`agent-scripts/`**: Standard-library-only Python tools implementing core workflow logic (`work_tracker.py`, `grill.py`, `adversarial_review.py`, `guidance_audit.py`) and artifact generators (`gen_skills.py`, `gen_interfaces.py`, `gen_adversarial_review.py`). `work_tracker.py`'s own backend is itself split across several modules (`work_tracker_impl.py`, `work_tracker_commands.py`, `work_tracker_mutation.py`, `work_tracker_storage.py`, `work_tracker_formatting.py`, `work_tracker_read.py`, `work_tracker_types.py`) — see `agent-scripts/AGENTS.md`'s "work_tracker stack: module map" for what each owns.
- **`claude/`**, **`copilot/`**, **`opencode/`**, **`agy/`**, **`pi/`**, **`codex/`**: Harness-specific configuration adapters, prompts, slash commands, and plugins mapped into user environments via [links.toml](../../links.toml).
- **`pi/`**: TypeScript ecosystem for the Pi assistant, housing custom extensions (such as `question-tool.ts` and `permission-gate.ts`) with a dedicated Node test suite run through `node:test` + the `expect` package.
- **`opencode/`**: Opencode's plugin/config port, with a separate npm toolchain and Node smoke suite that typechecks and loads each plugin factory against the exactly pinned `@opencode/plugin` v2 SDK (TUI plugins included).
- **`herdr_remote/`**: Independent remote-control bridge daemon (`aiohttp`) and static PWA for monitoring and prompting headless agent sessions over Tailscale (see [herdr-remote.md](herdr-remote.md)).
- **`githooks/`**: Repository pre-commit hooks preventing direct commits on `main`, enforcing seed SessionStart hook retention, and verifying documentation freshness.
- **`test/`**: Pytest suite operating under a sandboxed `HOME` environment with mocked subprocess calls to verify installer, guards, and link invariants.

### Herdr integration ownership

**Herdr integrations are not managed here.** Herdr installs its own
agent-state hook into each harness it supports (`herdr integration install
<harness>`), and that command — not this repo — is how they are added or
updated. This toolkit seeds no herdr hook entry and treats a herdr-managed
entry as herdr's own: the drift checks ignore it, `fix`/`--reseed` preserve
it, and `sync-to-seed`/`--adopt` never copy it into a repo seed. The live hook
configs this repo seeds (`claude/settings.json`, `agy/hooks.json`) are
copy-once copies rather than symlinks for exactly this reason, so a
third-party installer writes the live file and never a tracked one.

### Toolkit data paths

| Path | Status | What it holds |
| :--- | :--- | :--- |
| `~/.agent-toolkit/data/backlog/` | **Created on first use** by `work_tracker.py` | The backlog/pending store (items.json, pending_items.json, _meta.json, journal.jsonl). Per-user by construction — it lives in your home, not in the repo. Resolved at each use by `agent_toolkit_paths.path_for("work-items")` (honors `AGENT_TOOLKIT_HOME`). With the override set elsewhere, `install.py` makes `~/.agent-toolkit` a symlink to that root so the literal paths below resolve into the same tree; the directory is otherwise left as-is. There is no `XDG_DATA_HOME` support. Out-of-scope concepts live in the sibling `~/.agent-toolkit/data/backlog-out-of-scope/`, not nested under this path. |
| `~/.agent-toolkit/data/grill/` | **Created on first use** by `grill.py` and `adversarial_review.py` | Spec, plan, and critique artifacts written by the `/spec`, `/grill-me`, and `/adversarial-review` skills. Resolved the same way, as `path_for("decisions")`. |
| `~/.agent-toolkit/data/to-tickets/` | **Created on first use** by `to_tickets_runner.py` | Batch files drafted by the `/to-tickets` skill. |
| `~/.secrets` (or wherever you keep shell env) | **Expected, user-supplied — never created by the installer** | This machine's `ADVERSARIAL_REVIEW_*` model pools live here. The toolkit itself never opens this file — it reads environment variables, however you set them. |

---

## 3. High-Level Architecture Flow

```mermaid
flowchart TD
    User([User Prompt / Slash Command]) --> Harness[AI Agent Harness]
    Harness -->|Pre-Tool Guard Hook| Guard[guard_rails.py]
    Guard -->|Allow Execution| ToolCall[Tool Invocation]
    Guard -->|Refuse Unsafe Action| Block[Abort / Explain Guard Rule]

    ToolCall --> CoreScripts[agent-scripts: work_tracker / grill / adversarial_review]
    CoreScripts --> Backlog[(Backlog State Store)]
    CoreScripts --> GitOps[Git Worktrees & Repositories]
    CoreScripts --> Adversarial[LLM Backend Critique Pool]
```

---

## 4. Core Lifecycle Flows

### Lifecycle 1: `/backlog-item` Gated Execution

The `/backlog-item` workflow governs structured, test-driven implementation of tasks with mandatory verification gates.

```mermaid
flowchart TD
    Start([1. Resolve & Show]) --> CheckStatus{In Progress?}
    CheckStatus -->|Yes| Halt[Stop: Existing Claim]
    CheckStatus -->|No| Claim[2. Claim & Start]
    Claim --> Branch[3. Create Isolated Worktree]
    Branch --> Baseline[4. Run Baseline Tests]
    Baseline --> Spec[5. Draft Structured Spec]
    Spec --> GateCheck{Judgment Steps?}
    GateCheck -->|Yes| GateSet[Set Item Gate]
    GateSet --> Critique[6. Adversarial Critique: adversarial-review]
    GateCheck -->|No| Handoff[7. Executor Handoff]
    Critique --> Handoff
    Handoff --> TDD[8. Red / Green TDD]
    TDD --> Verify[9. Stage Intended Files, Verify Staged Tree]
    Verify --> GateCommit[10. User Gate: Commit Approval]
    GateCommit --> GateLand[11. User Gate: Land / Push / Cleanup]
    GateLand --> Close[12. Review & Approve in work_tracker]
```

- **Resolution & Claim**: Loads the record via `work_tracker.py show <slug>`. An item closed as OBE (overtaken by events) stops here until the user confirms it is still needed. Prevents conflicting concurrent execution by inspecting and claiming ownership.
- **Worktree Isolation**: Allocates a fresh worktree (`../<repo>-<slug>`) and bootstraps local dependencies (`bootstrap-worktree.sh`).
- **Spec & Gate Classification**: Tasks involving design choices or requirement interpretation trigger gate criteria (`gate-set`) and require an adversarial critique pass (`adversarial_review.py`).
- **Explicit Approval Gates**: Commits and repository merges require mandatory, separate user approval pauses.

Workers run this same lifecycle rather than replacing it. The foreman launches
one worker per item (`herdr_queue_runner.py launch --slug`), only for
`worker_safe` items, and reviews and lands each one itself; capture offers
reach it through the worker's digest file.

---

### Lifecycle 2: Automated Guard Rails & Pre-Tool Enforcement

Guard rails intercept agent tool execution at runtime to prevent accidental repo corruption, unisolated modifications, and dirty commits.

```mermaid
flowchart LR
    ToolRequest[Tool Execution Request] --> HookRouter{Harness Hook Event}
    HookRouter -->|Claude: PreToolUse| GuardScript[guard_rails.py]
    HookRouter -->|Copilot: preToolUse| GuardScript
    HookRouter -->|OpenCode: tool.execute.before| GuardScript
    HookRouter -->|AGY: PreToolUse| GuardScript
    HookRouter -->|Pi: tool_call event| GuardScript

    GuardScript --> Evaluator{Safety Checks}
    Evaluator -->|Commit on main| Deny[Exit Non-Zero / Reject]
    Evaluator -->|Write outside worktree| Deny
    Evaluator -->|Safe operation| Allow[Proceed to Tool Execution]
```

- **Main Checkout Protection**: Blocks commands attempting `git commit` directly within a root/main checkout when an active backlog task requires a worktree.
- **Dangerous Operations Guard**: Detects recursive deletes (`rm -rf`) against sensitive or non-worktree paths.
- **Git Commit Target Resolution**: Resolves `-C`, chained `cd`, and subshell environments to verify the true git target repository before permitting a commit.
- **Pre-Commit Hook Interception**: Git-level pre-commit hook verifies generated interfaces and prevents lossy rewrites of hook groups.

---

### Lifecycle 3: Settings Drift & Link Management

The toolkit uses a single manifest-driven system to synchronize configuration, instructions, and skills into harness configuration trees.

```mermaid
flowchart TD
    RepoRoot[Agent Toolkit Repo] --> Manifest[links.toml]
    Manifest --> Installer[install.py]
    Installer --> Symlinks[Symlink Projections: ~/.claude, ~/.copilot, ~/.config/opencode, ~/.gemini, ~/.pi]
    Installer --> Copies[Copy Projections: ~/.codex/skills/ - Non-Symlinking Harvester]
```

- **Manifest Contract (`links.toml`)**: Maps repository source paths to target home directory locations across harnesses.
- **Symlink vs. Copy Mechanics**: Most harnesses consume live symlinks (`120000` mode), allowing instant development reflection. Harnesses that refuse symlink resolution (e.g., Codex CLI's skill harvester) receive direct file copies via `sync_codex_skills()`.
- **Instruction Pairing (`AGENTS.md` + `CLAUDE.md`)**: Subtrees maintain a canonical `AGENTS.md` paired with a sibling `CLAUDE.md` symlink to satisfy conflicting harness discovery requirements.

---

### Lifecycle 4: Cross-Harness Code Generation & Synchronization

To eliminate drift across six divergent harness skill formats, documentation and skills are compiled from shared templates and source docstrings.

```mermaid
flowchart TD
    Templates[templates/*.tmpl] --> GenSkills[agent-scripts/gen_skills.py]
    Capabilities[CAPABILITY_TABLE] --> GenSkills
    GenSkills --> GeneratedSkills[Generated Skills in claude/, copilot/, opencode/, agy/, pi/, codex/]

    Docstrings[Python Script Docstrings] --> GenInterfaces[agent-scripts/gen_interfaces.py]
    GenInterfaces --> InterfacesDoc[INTERFACES.md]

    GenSkills --> CheckGate{CI / githooks --check}
    GenInterfaces --> CheckGate
    CheckGate -->|Drift Detected| FailCommit[Refuse Commit]
    CheckGate -->|Clean| PassCommit[Accept Commit]
```

- **Template Compilation**: `gen_skills.py` evaluates harness capabilities (e.g., whether a structured question widget exists or plain text is required) and emits harness-tailored skill definitions.
- **Interface Introspection**: `gen_interfaces.py` introspects `argparse` definitions and docstrings across `agent-scripts/`, maintaining `INTERFACES.md` as a live reference.
- **Integrity Enforcement**: `python3 agent-scripts/gen_interfaces.py --check` runs during testing and pre-commit checks, failing immediately if documented contracts diverge from implementation.

---

## 5. Related Documentation & References

- [AGENTS.md](../../AGENTS.md): Repository standards, worktree setup, and harness parity guidelines.
- [README.md](../../README.md): Quick start, installation, harness setup notes, and command catalog.
- [STYLE.md](../../STYLE.md): Engineering standards, type annotations, and CLI ergonomics.
- [INTERFACES.md](../../INTERFACES.md): Complete interface inventory of all scripts and generators.
- [progressive-disclosure-rubric.md](progressive-disclosure-rubric.md): Guidelines for structuring multi-tier repository guidance.
- [herdr-remote.md](herdr-remote.md): Architecture documentation for the remote-control HTTP bridge and PWA.
