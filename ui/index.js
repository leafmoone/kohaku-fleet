/**
 * KohakuTerrarium UI extension entry for kohaku-fleet.
 * Registers the Fleet Studio tab, Settings section, Statusbar item,
 * v2 Shell stage overlay, and open-fleet command.
 */

import { defineExtension } from "@kohakuterrarium/ui-sdk"

import { createFleetStore, disposeFleetStore } from "./src/api.js"
import { createSettingsView } from "./src/SettingsView.js"
import { createDockStageOverlay, createStatusBarItem } from "./src/StatusBarItem.js"
import { createStudioView } from "./src/StudioView.js"

export default defineExtension((kt) => {
  const store = createFleetStore(kt)

  kt.registerTab("fleet-studio", createStudioView(store), {})
  if (typeof kt.registerSettingsSection === "function") {
    kt.registerSettingsSection("fleet-settings", createSettingsView(store), {})
  } else if (typeof kt.registerSettings === "function") {
    kt.registerSettings("fleet-settings", createSettingsView(store), {})
  }
  kt.registerStatusItem("fleet-status", createStatusBarItem(store), {})
  kt.registerOverlay("stage", createDockStageOverlay(store), {})
  kt.registerCommand("open-fleet", () => {
    store.openStudio()
  })

  kt.onDispose(() => {
    disposeFleetStore()
  })
})
