import assert from "node:assert/strict"
import { describe, test } from "node:test"
import {
  badgesFor,
  columnWidths,
  compareModels,
  computeRowFields,
  formatContext,
  formatCost,
  formatVariantInfo,
  groupAndSortModels,
  matchesFilter,
  modelCostScore,
  modelRef,
  nextSortMode,
  normalizeModel,
  parseModelRef,
  rowLabel,
  switchSessionModel,
  type PickerModel,
} from "../tui/model-picker/tui"

// Fixtures follow the v2 ModelInfo shape: cost is a tiered array and
// capabilities.input is a list of modalities. normalizeModel() narrows these
// to the picker's own PickerModel shape, which is what the helpers operate on.
type ModelInfoFixture = {
  id: string
  providerID: string
  name?: string
  cost?: ReadonlyArray<{ tier?: unknown; input?: number; output?: number }>
  limit?: { context?: number }
  capabilities?: { input?: readonly string[]; reasoning?: boolean }
  variants?: ReadonlyArray<string | { id: string }>
  enabled?: boolean
}

function makeModel(overrides: Partial<ModelInfoFixture> = {}): PickerModel {
  return normalizeModel({
    id: "claude-sonnet-4-5",
    providerID: "anthropic",
    name: "Claude Sonnet 4.5",
    cost: [{ input: 3, output: 15 }],
    limit: { context: 200_000 },
    capabilities: { input: ["text", "image", "pdf"], reasoning: true },
    ...overrides,
  })
}

describe("formatContext", () => {
  test("renders token counts as K and M", () => {
    assert.equal(formatContext(200_000), "200K")
    assert.equal(formatContext(1_000_000), "1.0M")
    assert.equal(formatContext(1_048_576), "1.0M")
    assert.equal(formatContext(128_000), "128K")
    assert.equal(formatContext(2_000_000), "2.0M")
    assert.equal(formatContext(999), "999")
  })

  test("missing or non-positive context limits degrade to a dash", () => {
    assert.equal(formatContext(undefined), "—")
    assert.equal(formatContext(0), "—")
    assert.equal(formatContext(-10), "—")
  })
})

describe("formatCost", () => {
  test("renders per-1M input / output rates", () => {
    assert.equal(formatCost({ input: 3, output: 15 }), "$3.00 / $15.00")
  })

  test("zero on both sides reads as free", () => {
    assert.equal(formatCost({ input: 0, output: 0 }), "free")
  })

  test("missing rates degrade to a dash, never NaN", () => {
    assert.equal(formatCost(undefined), "—")
    assert.equal(formatCost({ input: Number.NaN, output: 10 }), "—")
    assert.equal(formatCost({} as { input: number; output: number }), "—")
  })
})

describe("modelCostScore", () => {
  test("computes sum of input and output", () => {
    assert.equal(modelCostScore({ input: 3, output: 15 }), 18)
    assert.equal(modelCostScore({ input: 0, output: 0 }), 0)
    assert.equal(modelCostScore(undefined), Number.POSITIVE_INFINITY)
  })
})

describe("modelRef and parseModelRef", () => {
  test("builds provider/id from a model or explicit parts", () => {
    assert.equal(modelRef({ providerID: "anthropic", id: "sonnet" }), "anthropic/sonnet")
    assert.equal(modelRef("anthropic", "sonnet"), "anthropic/sonnet")
  })

  test("splits at the first slash, keeping slashes in the model id", () => {
    assert.deepEqual(parseModelRef("openrouter/meta/llama"), {
      providerID: "openrouter",
      modelID: "meta/llama",
    })
    assert.equal(parseModelRef("nope"), undefined)
    assert.equal(parseModelRef("/leading"), undefined)
    assert.equal(parseModelRef("trailing/"), undefined)
  })
})

describe("normalizeModel", () => {
  test("picks the untiered cost entry from a tiered v2 array", () => {
    const model = normalizeModel({
      id: "x",
      providerID: "p",
      cost: [
        { tier: { type: "context", size: 200_000 }, input: 6, output: 30 },
        { input: 3, output: 15 },
      ],
    })
    assert.deepEqual(model.cost, { input: 3, output: 15 })
  })

  test("preserves capabilities and variant lists", () => {
    const model = normalizeModel({
      id: "x",
      providerID: "p",
      capabilities: { input: ["text", "image"], reasoning: true },
      variants: [{ id: "thinking" }],
      enabled: false,
    })
    assert.deepEqual(model.capabilities, { input: ["text", "image"], reasoning: true })
    assert.deepEqual(model.variants, [{ id: "thinking" }])
    assert.equal(model.enabled, false)
  })
})

describe("compareModels and sorting", () => {
  test("sorts by name (provider then model ID)", () => {
    const a = makeModel({ providerID: "openai", id: "gpt-4" })
    const b = makeModel({ providerID: "anthropic", id: "claude-sonnet" })
    const c = makeModel({ providerID: "anthropic", id: "claude-opus" })

    const list = [a, b, c]
    list.sort((x, y) => compareModels(x, y, "name"))
    assert.deepEqual(
      list.map((m) => modelRef(m)),
      ["anthropic/claude-opus", "anthropic/claude-sonnet", "openai/gpt-4"],
    )
  })

  test("sorts price-asc: cheapest first, missing prices last, stable ties", () => {
    const sonnet = makeModel({
      providerID: "anthropic",
      id: "sonnet",
      cost: [{ input: 3, output: 15 }],
    })
    const free = makeModel({
      providerID: "ollama",
      id: "llama",
      cost: [{ input: 0, output: 0 }],
    })
    const mini = makeModel({
      providerID: "openai",
      id: "mini",
      cost: [{ input: 0.15, output: 0.6 }],
    })
    const unknown = makeModel({ providerID: "custom", id: "x", cost: undefined })

    const list = [sonnet, free, mini, unknown]
    list.sort((x, y) => compareModels(x, y, "price-asc"))
    assert.deepEqual(
      list.map((m) => modelRef(m)),
      ["ollama/llama", "openai/mini", "anthropic/sonnet", "custom/x"],
    )
  })

  test("sorts price-desc: most expensive first, free after expensive, missing prices last", () => {
    const sonnet = makeModel({
      providerID: "anthropic",
      id: "sonnet",
      cost: [{ input: 3, output: 15 }],
    })
    const free = makeModel({
      providerID: "ollama",
      id: "llama",
      cost: [{ input: 0, output: 0 }],
    })
    const mini = makeModel({
      providerID: "openai",
      id: "mini",
      cost: [{ input: 0.15, output: 0.6 }],
    })
    const unknown = makeModel({ providerID: "custom", id: "x", cost: undefined })

    const list = [sonnet, free, mini, unknown]
    list.sort((x, y) => compareModels(x, y, "price-desc"))
    assert.deepEqual(
      list.map((m) => modelRef(m)),
      ["anthropic/sonnet", "openai/mini", "ollama/llama", "custom/x"],
    )
  })

  test("nextSortMode cycles name -> price-asc -> price-desc -> name", () => {
    assert.equal(nextSortMode("name"), "price-asc")
    assert.equal(nextSortMode("price-asc"), "price-desc")
    assert.equal(nextSortMode("price-desc"), "name")
  })
})

describe("matchesFilter", () => {
  test("matches subsequence case-insensitively against provider/id", () => {
    assert.equal(matchesFilter("anthropic/claude-sonnet-4-5", "sonnet"), true)
    assert.equal(matchesFilter("anthropic/claude-sonnet-4-5", "CLAUDE"), true)
    assert.equal(matchesFilter("anthropic/claude-sonnet-4-5", "ant-son"), true)
    assert.equal(matchesFilter("anthropic/claude-sonnet-4-5", "xyz"), false)
    assert.equal(matchesFilter("anthropic/claude-sonnet-4-5", ""), true)
  })
})

describe("badgesFor", () => {
  test("renders badges for reasoning, vision, and disabled", () => {
    const m = makeModel()
    const badges = badgesFor(m, { disabled: true })
    assert.ok(badges.includes("[reasoning]"))
    assert.ok(badges.includes("[vision]"))
    assert.ok(badges.includes("[disabled]"))
  })

  test("renders no badges when nothing applies", () => {
    const m = makeModel({
      capabilities: { input: ["text"], reasoning: false },
      enabled: true,
    })
    assert.equal(badgesFor(m), "")
  })
})

describe("formatVariantInfo", () => {
  test("labels variants as explicitly untested and unapplied", () => {
    const m = makeModel({ variants: [{ id: "thinking" }, { id: "fast" }] })
    const info = formatVariantInfo(m)
    assert.ok(info.includes("thinking"))
    assert.ok(info.includes("fast"))
    assert.ok(info.includes("untested / unapplied by this overlay"))
  })

  test("returns empty string when model has no variants", () => {
    const m = makeModel({ variants: undefined })
    assert.equal(formatVariantInfo(m), "")
  })
})

describe("groupAndSortModels", () => {
  test("handles empty providers gracefully", () => {
    const items = groupAndSortModels([], [], "name")
    assert.deepEqual(items, [])
  })

  test("falls back to the provider id when no provider row matches", () => {
    const items = groupAndSortModels([makeModel({ providerID: "ghost", id: "m" })], [], "name")
    assert.equal(items.length, 1)
    assert.equal(items[0]?.provider.name, "ghost")
  })

  test("filters models by reference without dropping providers", () => {
    const models: ModelInfoFixture[] = [
      { id: "sonnet", providerID: "anthropic" },
      { id: "opus", providerID: "anthropic" },
      { id: "gpt4", providerID: "openai" },
    ]
    const providers = [
      { id: "anthropic", name: "Anthropic" },
      { id: "openai", name: "OpenAI" },
    ]

    const filtered = groupAndSortModels(models, providers, "name", "sonnet")
    assert.equal(filtered.length, 1)
    assert.equal(filtered[0]?.model.id, "sonnet")
    assert.equal(filtered[0]?.provider.name, "Anthropic")
  })
})

describe("switchSessionModel", () => {
  test("switches through the v2 session client", async () => {
    let call: { sessionID: string; model: { id: string; providerID: string } } | null = null
    const client = {
      session: {
        switchModel: async (input: {
          sessionID: string
          model: { id: string; providerID: string }
        }) => {
          call = input
        },
      },
    }

    const res = await switchSessionModel(client, "ses_1", "openrouter/meta/llama")
    assert.equal(res.ok, true)
    assert.deepEqual(call, {
      sessionID: "ses_1",
      model: { providerID: "openrouter", id: "meta/llama" },
    })
  })

  test("reports a bad reference without calling the client", async () => {
    const client = {
      session: {
        switchModel: async () => {
          throw new Error("must not be called")
        },
      },
    }
    const res = await switchSessionModel(client, "ses_1", "not-a-ref")
    assert.equal(res.ok, false)
    assert.ok(res.error?.includes("Not a model reference"))
  })

  test("surfaces the client error", async () => {
    const client = {
      session: {
        switchModel: async () => {
          throw new Error("network error")
        },
      },
    }
    const res = await switchSessionModel(client, "ses_1", "anthropic/sonnet")
    assert.equal(res.ok, false)
    assert.ok(res.error?.includes("network error"))
  })
})

describe("columnWidths", () => {
  test("computes max ctxWidth and costWidth over models", () => {
    const m1 = makeModel({
      limit: { context: 200_000 },
      cost: [{ input: 3, output: 15 }],
    })
    const m2 = makeModel({
      limit: { context: 1_000_000 },
      cost: [{ input: 0, output: 0 }],
    })
    const widths = columnWidths([m1, m2])
    assert.equal(widths.ctxWidth, 4) // "1.0M".length or "200K".length = 4
    assert.equal(widths.costWidth, 14) // "$3.00 / $15.00".length = 14
  })

  test("defaults to 1 for empty list", () => {
    const widths = columnWidths([])
    assert.equal(widths.ctxWidth, 1)
    assert.equal(widths.costWidth, 1)
  })
})

describe("computeRowFields and rowLabel", () => {
  test("computeRowFields decomposes row parts and computes correct padding", () => {
    const m = makeModel({
      providerID: "anthropic",
      id: "claude-sonnet-4-5",
      capabilities: { input: ["text"], reasoning: false },
    })
    const fields = computeRowFields(m, { ctxWidth: 6, costWidth: 15, rowWidth: 80 })
    assert.equal(fields.ref, "anthropic/claude-sonnet-4-5")
    assert.equal(fields.badgeText, "")
    assert.equal(fields.dot, "")
    assert.ok(fields.pad > 0)
  })

  test("shows provider/id, context, and per-1M cost", () => {
    const m = makeModel({
      providerID: "anthropic",
      id: "claude-sonnet-4-5",
      capabilities: { input: ["text"], reasoning: false },
    })
    assert.equal(rowLabel(m), "anthropic/claude-sonnet-4-5  200K context  $3.00 / $15.00")
  })

  test("badges mark reasoning, vision, and disabled; the active model gets a dot", () => {
    const m = makeModel({
      capabilities: { input: ["text", "image"], reasoning: false },
    })
    assert.ok(rowLabel(m).includes("[vision]"))
    assert.ok(rowLabel(m, { disabled: true }).includes("[disabled]"))
    assert.ok(rowLabel(m, { isActive: true }).includes("●"))
  })

  test("columnWidths + rowWidth right-align context and cost regardless of name length", () => {
    const models = [
      makeModel({ providerID: "a", id: "short" }),
      makeModel({
        providerID: "opencode-go",
        id: "a-very-long-model-id-for-testing",
        limit: { context: 1_048_576 },
      }),
      makeModel({
        providerID: "x",
        id: "b",
        cost: [{ input: 0, output: 0 }],
      }),
    ]
    const widths = columnWidths(models)
    const rowWidth = 80
    const rows = models.map((m) => rowLabel(m, { ...widths, rowWidth }))
    const ctxStart = rows.map((r) => r.indexOf(" context"))
    assert.ok(ctxStart.every((c) => c === ctxStart[0]))
    assert.ok(rows.every((r) => r.length === rowWidth))
  })

  test("missing metadata degrades inside the row instead of NaN", () => {
    const m = makeModel({
      capabilities: { input: ["text"], reasoning: false },
      limit: { context: 0 },
      cost: [{ input: 0, output: 0 }],
    })
    const row = rowLabel(m)
    assert.ok(!row.includes("NaN"))
    assert.ok(row.includes("— context"))
    assert.ok(row.includes("free"))
  })
})
