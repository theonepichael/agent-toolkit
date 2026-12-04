import assert from "node:assert/strict"
import { test } from "node:test"
import guardRails from "../plugin/guard-rails"
import notify from "../plugin/notify"
import ruffFormatOnEdit from "../plugin/ruff-format-on-edit"
import trustSession from "../plugins/trust-session"
import modelPicker from "../tui/model-picker/tui"
import permissionGate from "../tui/permission-gate/tui"
import trustSessionTui from "../tui/trust-session/tui"

test("opencode server plugins export V2 definitions with id and setup", () => {
  for (const plugin of [guardRails, notify, ruffFormatOnEdit, trustSession]) {
    assert.equal(typeof plugin, "object")
    assert.equal(typeof plugin.id, "string")
    assert.equal(typeof plugin.setup, "function")
  }
})

// The TUI half uses the same v2 definition shape (Plugin.define), so the CLI
// plugin loader accepts it from a plugins/<name>/tui.ts directory. Ids carry a
// -tui suffix so the trust-session TUI part does not share an id with the
// server plugin of the same name.
test("opencode TUI plugins export V2 definitions with id and setup", () => {
  for (const plugin of [permissionGate, trustSessionTui, modelPicker]) {
    assert.equal(typeof plugin, "object")
    assert.equal(typeof plugin.id, "string")
    assert.ok(plugin.id.endsWith("-tui"), `${plugin.id} should end with -tui`)
    assert.equal(typeof plugin.setup, "function")
  }
})
