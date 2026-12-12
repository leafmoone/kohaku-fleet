/**
 * KohakuTerrarium UI extension entry for kohaku-fleet.
 * Registers the Fleet Studio tab, Settings section, Statusbar item,
 * v2 Shell stage overlay, and open-fleet command.
 */

import { defineAsyncComponent } from "vue"
import { defineExtension } from "@kohakuterrarium/ui-sdk"

import { createFleetStore, disposeFleetStore } from "./src/api.js"
import { createDockStageOverlay, createStatusBarItem } from "./src/StatusBarItem.js"

async function importUiModule(kt, relPath, relativeFallback) {
  let url = ""
  if (kt && typeof kt.assetUrl === "function") {
    try {
      url = kt.assetUrl(relPath)
    } catch (_noToken) {
      url = ""
    }
  }
  if (!url) {
    return relativeFallback()
  }
  try {
    return await import(/* @vite-ignore */ url)
  } catch (_first) {
    if (typeof kt.freshAssetUrl !== "function") {
      throw _first
    }
    const freshUrl = await kt.freshAssetUrl(relPath)
    return import(/* @vite-ignore */ freshUrl)
  }
}

export default defineExtension((kt) => {
  const store = createFleetStore(kt)

  const LazyStudioView = defineAsyncComponent(() =>
    importUiModule(kt, "src/StudioView.js", () => import("./src/StudioView.js")).then(
      (mod) => mod.createStudioView(store),
    ),
  )
  const LazySettingsView = defineAsyncComponent(() =>
    importUiModule(kt, "src/SettingsView.js", () => import("./src/SettingsView.js")).then(
      (mod) => mod.createSettingsView(store),
    ),
  )

  kt.registerTab("fleet-studio", LazyStudioView, {})
  if (typeof kt.registerSettingsSection === "function") {
    kt.registerSettingsSection("fleet-settings", LazySettingsView, {})
  } else if (typeof kt.registerSettings === "function") {
    kt.registerSettings("fleet-settings", LazySettingsView, {})
  }
  kt.registerStatusItem("fleet-status", createStatusBarItem(store), {})
  kt.registerOverlay("stage", createDockStageOverlay(store), {})
  kt.registerCommand("open-fleet", () => {
    store.openStudio()
  })

  kt.onDispose(() => {
    disposeFleetStore(store)
  })
})
