import { Plugin } from "@opencode/plugin/tui"
import type { Context } from "@opencode/plugin/tui/context"

// Model comparison picker, ported to the opencode v2 TUI plugin API.
//
// The v2 data layer keeps providers and models in separate collections and
// models arrive as ModelInfo (cost is a tiered array, capabilities.input is a
// list of modalities). The helpers below work on the small PickerModel shape
// that normalizeModel() produces, which keeps them independent of the wire
// schema and testable without an opencode runtime.

export type SortMode = "name" | "price-asc" | "price-desc"

export interface PickerModel {
  providerID: string
  id: string
  name?: string
  cost?: { input?: number; output?: number }
  limit?: { context?: number }
  capabilities?: { input?: readonly string[]; reasoning?: boolean }
  variants?: readonly (string | { id: string })[]
  enabled?: boolean
}

export interface PickerProvider {
  id: string
  name: string
}

export interface ModelItem {
  provider: PickerProvider
  model: PickerModel
  ref: string
}

/** Canonical "provider/id" reference for a model. */
export function modelRef(
  providerOrModel: string | { providerID?: string; provider?: string; id?: string },
  modelID?: string,
): string {
  if (typeof providerOrModel === "object" && providerOrModel !== null) {
    const p = providerOrModel.providerID ?? providerOrModel.provider ?? ""
    const id = providerOrModel.id ?? ""
    return p && id ? `${p}/${id}` : id || p
  }
  return `${providerOrModel}/${modelID}`
}

/** Split a "provider/id" reference; model ids may contain "/" themselves. */
export function parseModelRef(ref: string): { providerID: string; modelID: string } | undefined {
  const at = ref.indexOf("/")
  if (at <= 0 || at === ref.length - 1) return undefined
  return { providerID: ref.slice(0, at), modelID: ref.slice(at + 1) }
}

/** Type guard: Array.isArray does not narrow a readonly-array union. */
function isCostTiers(
  value: unknown,
): value is ReadonlyArray<{ tier?: unknown; input?: number; output?: number }> {
  return Array.isArray(value)
}

/** Narrow a v2 ModelInfo (or a test fixture) to the picker's own shape. */
export function normalizeModel(info: {
  id: string
  providerID: string
  name?: string
  cost?:
    | { input?: number; output?: number }
    | ReadonlyArray<{ tier?: unknown; input?: number; output?: number }>
  limit?: { context?: number }
  capabilities?: { input?: readonly string[]; reasoning?: boolean }
  variants?: ReadonlyArray<string | { id: string }>
  enabled?: boolean
}): PickerModel {
  let cost: PickerModel["cost"]
  if (isCostTiers(info.cost)) {
    const base = info.cost.find((entry) => entry.tier === undefined) ?? info.cost[0]
    if (base) cost = { input: base.input, output: base.output }
  } else {
    cost = info.cost
  }
  return {
    providerID: info.providerID,
    id: info.id,
    ...(info.name === undefined ? {} : { name: info.name }),
    ...(cost === undefined ? {} : { cost }),
    ...(info.limit === undefined ? {} : { limit: info.limit }),
    ...(info.capabilities === undefined ? {} : { capabilities: info.capabilities }),
    ...(info.variants === undefined ? {} : { variants: info.variants }),
    ...(info.enabled === undefined ? {} : { enabled: info.enabled }),
  }
}

function trimNum(n: number): string {
  const rounded = Math.round(n * 10) / 10
  return Number.isInteger(rounded) ? String(rounded) : rounded.toFixed(1)
}

/** Format context limit as e.g. "200K" or "1.0M", or "—" if missing/non-positive. */
export function formatContext(tokens: number | undefined): string {
  if (tokens === undefined || tokens <= 0 || Number.isNaN(tokens)) return "—"
  if (tokens >= 1_000_000) return `${(tokens / 1_000_000).toFixed(1)}M`
  if (tokens >= 1_000) return `${trimNum(tokens / 1_000)}K`
  return String(tokens)
}

/** Format input/output cost per 1M tokens, "free" when both are zero, or "—" when missing. */
export function formatCost(cost: { input?: number; output?: number } | undefined): string {
  if (!cost || typeof cost.input !== "number" || typeof cost.output !== "number") return "—"
  if (Number.isNaN(cost.input) || Number.isNaN(cost.output)) return "—"
  if (cost.input === 0 && cost.output === 0) return "free"
  return `$${cost.input.toFixed(2)} / $${cost.output.toFixed(2)}`
}

/** Numerical score for sorting models by price ($in + $out). Missing prices return infinity. */
export function modelCostScore(cost: { input?: number; output?: number } | undefined): number {
  if (
    !cost ||
    typeof cost.input !== "number" ||
    typeof cost.output !== "number" ||
    Number.isNaN(cost.input) ||
    Number.isNaN(cost.output)
  ) {
    return Number.POSITIVE_INFINITY
  }
  return cost.input + cost.output
}

/** Comparator for models supporting name, price-asc, and price-desc. */
export function compareModels(
  a: Pick<PickerModel, "id" | "providerID" | "cost">,
  b: Pick<PickerModel, "id" | "providerID" | "cost">,
  mode: SortMode = "name",
): number {
  if (mode === "price-asc") {
    const scoreA = modelCostScore(a.cost)
    const scoreB = modelCostScore(b.cost)
    if (scoreA !== scoreB) return scoreA - scoreB
  } else if (mode === "price-desc") {
    const scoreA = modelCostScore(a.cost)
    const scoreB = modelCostScore(b.cost)
    if (Number.isFinite(scoreA) && Number.isFinite(scoreB)) {
      if (scoreA !== scoreB) return scoreB - scoreA
    } else if (Number.isFinite(scoreA)) {
      return -1
    } else if (Number.isFinite(scoreB)) {
      return 1
    }
  }
  return a.providerID.localeCompare(b.providerID) || a.id.localeCompare(b.id)
}

/** Subsequence filter matching case-insensitively. */
export function matchesFilter(target: string, query: string): boolean {
  if (!query) return true
  const lower = target.toLowerCase()
  const q = query.toLowerCase()
  let start = 0
  for (const ch of q) {
    const at = lower.indexOf(ch, start)
    if (at === -1) return false
    start = at + 1
  }
  return true
}

/** Bracketed badge chips for a row ("  [vision] [disabled]"), or "" when none apply. */
export function badgesFor(
  model:
    | PickerModel
    | { capabilities?: { input?: readonly string[]; reasoning?: boolean }; reasoning?: boolean },
  opts: { disabled?: boolean } = {},
): string {
  const badges: string[] = []
  const caps = (model as { capabilities?: { input?: readonly string[]; reasoning?: boolean } })
    .capabilities
  const hasReasoning = Boolean(caps?.reasoning ?? (model as { reasoning?: boolean }).reasoning)
  const hasVision = Boolean(caps?.input?.includes("image"))
  if (hasReasoning) badges.push("[reasoning]")
  if (hasVision) badges.push("[vision]")
  if (opts.disabled) badges.push("[disabled]")
  return badges.length > 0 ? `  ${badges.join(" ")}` : ""
}

/** Column widths (over the current set) keeping context and cost values aligned across rows. */
export function columnWidths(models: PickerModel[]): { ctxWidth: number; costWidth: number } {
  return {
    ctxWidth:
      models.length > 0
        ? Math.max(...models.map((m) => formatContext(m.limit?.context).length))
        : 1,
    costWidth: models.length > 0 ? Math.max(...models.map((m) => formatCost(m.cost).length)) : 1,
  }
}

/** Plain fields shared across row formatters. */
export interface RowFields {
  dot: string
  ref: string
  badgeText: string
  ctxText: string
  costText: string
  pad: number
}

/** Compute the plain-text pieces of a row matching the original picker layout. */
export function computeRowFields(
  model: PickerModel,
  opts: {
    isActive?: boolean
    disabled?: boolean
    ctxWidth?: number
    costWidth?: number
    rowWidth?: number
  } = {},
): RowFields {
  const badgeText = badgesFor(model, { disabled: opts.disabled })
  const dot = opts.isActive ? "● " : ""
  let ref = modelRef(model)
  const ctx = formatContext(model.limit?.context)
  const ctxText = opts.ctxWidth ? ctx.padStart(opts.ctxWidth) : ctx
  const cost = formatCost(model.cost)
  const costText = opts.costWidth ? cost.padStart(opts.costWidth) : cost
  const rightLen = ctxText.length + " context".length + 2 + costText.length

  let pad = 2
  if (opts.rowWidth !== undefined) {
    const availableForLeft = Math.max(1, opts.rowWidth - rightLen - 2)
    const fixedLen = dot.length + badgeText.length
    if (fixedLen + ref.length > availableForLeft) {
      const maxRefLen = Math.max(1, availableForLeft - fixedLen)
      ref = ref.length > maxRefLen ? `${ref.slice(0, Math.max(1, maxRefLen - 1))}…` : ref
    }
    const leftLen = dot.length + ref.length + badgeText.length
    pad = Math.max(2, opts.rowWidth - leftLen - rightLen)
  }

  return { dot, ref, badgeText, ctxText, costText, pad }
}

/**
 * Plain-text row: "● provider/id  [badges]   200K context  $3.00 / $15.00".
 * Context and cost right-align within rowWidth when given.
 */
export function rowLabel(
  model: PickerModel,
  opts: {
    isActive?: boolean
    disabled?: boolean
    ctxWidth?: number
    costWidth?: number
    rowWidth?: number
  } = {},
): string {
  const f = computeRowFields(model, opts)
  return `${f.dot}${f.ref}${f.badgeText}${" ".repeat(f.pad)}${f.ctxText} context  ${f.costText}`
}

/** Format variant metadata with explicit untested / unapplied notice. */
export function formatVariantInfo(model: PickerModel): string {
  const names = (model.variants ?? []).map((variant) =>
    typeof variant === "string" ? variant : variant.id,
  )
  if (names.length === 0) return ""
  return `variants: ${names.join(", ")} (untested / unapplied by this overlay)`
}

/** Collect, filter, and sort models across providers. */
export function groupAndSortModels(
  models: ReadonlyArray<Parameters<typeof normalizeModel>[0]>,
  providers: ReadonlyArray<PickerProvider>,
  mode: SortMode,
  query = "",
): ModelItem[] {
  const byID = new Map(providers.map((provider) => [provider.id, provider]))
  const items: ModelItem[] = []
  for (const info of models) {
    const model = normalizeModel(info)
    const provider = byID.get(model.providerID) ?? {
      id: model.providerID,
      name: model.providerID,
    }
    const ref = modelRef(model)
    if (matchesFilter(ref, query)) {
      items.push({ provider, model, ref })
    }
  }
  items.sort((a, b) => compareModels(a.model, b.model, mode))
  return items
}

/** The next sort mode in the Tab cycle. */
export function nextSortMode(mode: SortMode): SortMode {
  return mode === "name" ? "price-asc" : mode === "price-asc" ? "price-desc" : "name"
}

/** Switch the open session's model through the v2 client. */
export async function switchSessionModel(
  client: {
    session: {
      switchModel(input: {
        sessionID: string
        model: { id: string; providerID: string }
      }): Promise<void>
    }
  },
  sessionID: string,
  ref: string,
): Promise<{ ok: boolean; error?: string }> {
  const parsed = parseModelRef(ref)
  if (!parsed) return { ok: false, error: `Not a model reference: ${ref}` }
  try {
    // The client's wire shape names the model field "id", while parseModelRef
    // keeps the older "modelID" name internally.
    await client.session.switchModel({
      sessionID,
      model: { id: parsed.modelID, providerID: parsed.providerID },
    })
    return { ok: true }
  } catch (err) {
    return { ok: false, error: err instanceof Error ? err.message : String(err) }
  }
}

function currentSessionID(ctx: Context): string | undefined {
  const route = ctx.ui.router.current()
  return route.type === "session" ? route.sessionID : undefined
}

function terminalWidth(): number {
  const columns = process.stdout?.columns
  return typeof columns === "number" && columns > 0 ? columns : 116
}

/** Open the comparison dialog; Tab re-sorts, Enter switches the session model. */
export async function openPicker(ctx: Context): Promise<void> {
  const location = ctx.location ?? ctx.data.location.default()
  let sortMode: SortMode = "name"
  let query = ""

  for (;;) {
    await Promise.all([
      ctx.data.location.provider.sync(location),
      ctx.data.location.model.sync(location),
    ])
    const providers = ctx.data.location.provider.list(location) ?? []
    const models = ctx.data.location.model.list(location) ?? []
    const items = groupAndSortModels(models, providers, sortMode)
    const widths = columnWidths(items.map((item) => item.model))
    const dialogWidth = Math.min(116, Math.max(60, terminalWidth() - 2))
    const rowWidth = Math.max(40, dialogWidth - 16)
    const selected = ctx.ui.model.current()
    const activeRef = selected ? `${selected.providerID}/${selected.modelID}` : undefined

    const options = items.map((item) => ({
      title: rowLabel(item.model, {
        ...widths,
        rowWidth,
        isActive: item.ref === activeRef,
        disabled: item.model.enabled === false,
      }),
      value: item.ref,
      category: (item.provider.name || item.provider.id).toUpperCase(),
      disabled: item.model.enabled === false,
    }))
    if (options.length === 0) {
      options.push({
        title: query ? "No matching models found" : "No models available",
        value: "",
        category: "",
        disabled: true,
      })
    }

    let resort = false
    const chosen = await ctx.ui.dialog.select({
      title: `Model Comparison (${sortMode}) — Tab: sort | Enter: switch`,
      placeholder: "Filter models by provider/id…",
      options,
      ...(activeRef === undefined ? {} : { current: activeRef }),
      search: (searchQuery, all) => {
        query = searchQuery
        return all.filter((option) => matchesFilter(option.title, searchQuery))
      },
      actions: [
        {
          bind: "tab",
          title: "Sort",
          selection: "none" as const,
          onTrigger: () => {
            resort = true
            ctx.ui.dialog.clear()
          },
        },
      ],
    })

    if (resort) {
      sortMode = nextSortMode(sortMode)
      continue
    }
    if (!chosen) return

    const sessionID = currentSessionID(ctx)
    if (!sessionID) {
      ctx.ui.toast.show({
        title: "Model Picker",
        message: "Open a session first",
        variant: "warning",
      })
      return
    }
    const result = await switchSessionModel(ctx.client, sessionID, chosen)
    if (result.ok) {
      ctx.ui.toast.show({
        title: "Model Picker",
        message: `Switched session model to ${chosen}`,
        variant: "success",
      })
    } else {
      ctx.ui.toast.show({
        title: "Model Picker",
        message: `Failed to switch model: ${result.error}`,
        variant: "error",
      })
    }
    return
  }
}

export const ModelPicker = Plugin.define({
  id: "model-picker-tui",
  setup(ctx) {
    ctx.keymap.layer(() => ({
      mode: "global",
      commands: [
        {
          id: "model-picker.open",
          title: "Model info: compare models",
          group: "Model info",
          bind: "<leader>o",
          palette: true,
          slash: { name: "model-info" },
          run: () => openPicker(ctx),
        },
      ],
      bindings: ["model-picker.open"],
    }))
  },
})

export default ModelPicker
