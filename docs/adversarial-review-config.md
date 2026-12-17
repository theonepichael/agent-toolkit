# Adversarial-review configuration

`agent-scripts/adversarial_review.py`'s model pools, reasoning effort and
timeouts are configured entirely through the environment. Every variable below
is optional — unset means the backend picks its own default — but if you want
pool rotation or pinned models, these are the contract. The built-in defaults,
the timeout cap and the per-backend timeout floors are defined in
`agent-scripts/adversarial_review.py` (and its `INTERFACES.md` entry).

The older `SECOND_OPINION_*` names are still read as a deprecated fallback
while `agent-scripts/rename_transition.py` lists them (using one prints a
one-line stderr deprecation warning; the new name is read first, and a present
new name wins even when set to an empty string). The fallback covers the
global timeout plus each backend's model, model pool and timeout variables.

| Variable | Purpose | Unset behavior |
| :--- | :--- | :--- |
| `ADVERSARIAL_REVIEW_AGY_MODEL` | Force the agy backend's model | agy's built-in default model |
| `ADVERSARIAL_REVIEW_AGY_MODEL_POOL` | Comma-separated agy model pool. A review without `--model-index` uses the single override when set, else takes its model from the pool — index order for an unkeyed or `--backend`-pinned call, least-recently-served model family for a rotating keyed one — and pool-skips forward; `--model-index` selects one entry (a pool-skip can still advance past it) | agy falls back to the single override or its built-in default |
| `ADVERSARIAL_REVIEW_PI_MODEL` / `_PI_MODEL_POOL` | Same contract for the pi backend | pi's configured default model |
| `ADVERSARIAL_REVIEW_OPENCODE_MODEL` / `_OPENCODE_MODEL_POOL` | Same contract for the opencode backend | opencode's live config |
| `ADVERSARIAL_REVIEW_COPILOT_MODEL` / `_COPILOT_MODEL_POOL` | Same contract for the copilot backend | copilot's implicit default routing |
| `ADVERSARIAL_REVIEW_CODEX_EFFORT` | Codex reasoning effort for reviews; the effort in Codex's own config file is ignored | the script's default effort |
| `ADVERSARIAL_REVIEW_CODEX_MODEL` / `_CODEX_MODEL_POOL` | Same contract for the codex backend | Codex CLI's own default model |
| `ADVERSARIAL_REVIEW_FAMILY_ALIASES` | `token=family,...` corrections to the model-family guess (the leading letters of a model id, after any provider prefix and its slash). It decides `--author-model` exclusion, the family order a rotating review picks by, and `probe`'s reported families. A provider-prefixed id like `anthropic.claude-sonnet` resolves to `anthropic`, so map it (`anthropic=claude`) | The heuristic's own answer; a repeated key keeps its last value |
| `ADVERSARIAL_REVIEW_TIMEOUT_SECONDS` (+ per-backend `_<BACKEND>_TIMEOUT_SECONDS`) | Per-call timeout budget in whole seconds; the global default, the cap and the per-backend floors live in `agent-scripts/adversarial_review.py` | Without a per-backend override, each backend waits at least its floor; a positive per-backend override replaces the floor and may go lower, but a backend-unspecific value below a floor does not drop that backend below its floor |

Three things worth knowing before you copy someone else's pool values:

- **Give the pools distinct model families.** A multi-round critique rotates
  across *(backend, model)* slots: each round prefers the model family that
  served least recently, then the backend that served least recently, then the
  slot that served least recently, and orders last any slot that failed earlier
  in the run. A pool holding several families is what lets a single-backend
  machine rotate across families; keyed reviews also rotate between slots of
  the same family by least-recently-served slot. `--author-model <own model id>`
  drops every candidate of the author's family from priority-order selection
  (an explicit `--model-index` disables that family filter and pins the named
  model; a single-model override is still filtered like a pool entry), which
  is the guarantee review-diff relies on (pools alone cannot give it), so keep
  the pools off the family you review with.
  `adversarial_review.py probe` warns on stderr when two
  backends' models share a family token (the leading letters of the model id,
  after any provider prefix). It cannot see a backend left at an unknown vendor
  default, so set a pool or a single override for each backend you use.

- **Copilot's `--model` flag requires a GitHub Copilot Pro or Enterprise
  plan.** On a free tier, every pooled model id is rejected with `Model X
  from --model flag is not available` — that wording describes an
  entitlement failure, not a wrong id. The script re-raises it as an
  entitlement error telling you to unset the copilot pool; on a free-tier
  account, leave `ADVERSARIAL_REVIEW_COPILOT_MODEL_POOL` unset, unset the
  legacy `SECOND_OPINION_COPILOT_MODEL_POOL` and `SECOND_OPINION_COPILOT_MODEL`
  too (an unset new name falls back to them), and unset any
  `ADVERSARIAL_REVIEW_COPILOT_MODEL` override, which also passes `--model`.
- **A missing pool is announced, not silent.** A review whose dispatched
  backend has no pool and no single-model override prints a one-line stderr
  notice naming the variable, where to set it, and a realistic example
  (suppressed by `--quiet`). The run still proceeds with the backend's
  default model — the notice is there so an unconfigured machine says so
  instead of quietly degrading.

Example pool configuration (in `~/.zshrc`, or a sourced secrets file such
as `~/.secrets`):

```zsh
export ADVERSARIAL_REVIEW_AGY_MODEL_POOL="gemini-4-hydrogen-high,gemini-4-argon-high"
export ADVERSARIAL_REVIEW_PI_MODEL_POOL="opencode-go/glm-5.2,opencode-go/glm-5.3-flash"
```

`~/.secrets` is user-supplied and never created by the installer; the toolkit
itself never opens it — it reads environment variables, however you set them.
