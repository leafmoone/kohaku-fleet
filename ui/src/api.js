/**
 * Shared reactive store and PackageUI / REST API bridge for kohaku-fleet.
 * Connects PackageUI actions with REST endpoints under /api/ext/kohaku-fleet.
 */

import { reactive } from "vue"
import { openTab } from "@kohakuterrarium/ui-sdk"

import { extractApiError, normalizeFleetState } from "./utils.js"

let sharedStore = null

/**
 * Create and register the singleton Fleet store bound to a KT extension context.
 */
export function createFleetStore(kt) {
  const initial = normalizeFleetState(null)
  const state = reactive({
    storage_backend: initial.storage_backend,
    pin_prompt_per_session: initial.pin_prompt_per_session,
    ssh_pubkeys: initial.ssh_pubkeys,
    credentials: initial.credentials,
    nodes: initial.nodes,
    overview: initial.overview,
    busy: false,
    error: "",
  })

  let ownerBridge = null

  function pkgName() {
    return kt && kt.package ? String(kt.package) : "kohaku-fleet"
  }

  function apiBase() {
    return `/api/ext/${encodeURIComponent(pkgName())}`
  }

  function applyState(rawState) {
    if (!rawState || typeof rawState !== "object") return
    const next = normalizeFleetState(rawState)
    state.storage_backend = next.storage_backend
    state.pin_prompt_per_session = next.pin_prompt_per_session
    state.ssh_pubkeys = next.ssh_pubkeys
    state.credentials = next.credentials
    state.nodes = next.nodes
    state.overview = next.overview
  }

  function attachOwner(owner) {
    ownerBridge = owner
    if (owner && owner.state && owner.state.value) {
      applyState(owner.state.value)
    }
  }

  async function callOwner(actionName, payload) {
    if (!ownerBridge || typeof ownerBridge.call !== "function") {
      throw new Error(`Owner bridge unavailable for action: ${actionName}`)
    }
    state.busy = true
    state.error = ""
    try {
      const res = await ownerBridge.call(actionName, payload)
      if (res && typeof res === "object") {
        if (res.state && typeof res.state === "object") {
          applyState(res.state)
        } else {
          applyState(res)
        }
      }
      return res
    } catch (err) {
      state.error = extractApiError(err, actionName)
      throw err
    } finally {
      state.busy = false
    }
  }

  async function apiPost(path, body) {
    state.error = ""
    if (kt && kt.api && typeof kt.api.post === "function") {
      const resp = await kt.api.post(path, body)
      const data = resp && resp.data !== undefined ? resp.data : resp
      if (data && typeof data === "object" && data.state && typeof data.state === "object") {
        applyState(data.state)
      }
      return data
    }
    const resp = await fetch(`${apiBase()}${path}`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
      credentials: "same-origin",
    })
    if (!resp.ok) {
      throw new Error((await resp.text()) || `HTTP ${resp.status}`)
    }
    const data = await resp.json()
    if (data && typeof data === "object" && data.state && typeof data.state === "object") {
      applyState(data.state)
    }
    return data
  }

  function openStudio() {
    if (kt && typeof kt.openTab === "function") {
      kt.openTab("fleet-studio")
      return
    }
    openTab(`${pkgName()}/fleet-studio`)
  }

  function openSettings() {
    openTab({
      kind: "settings",
      id: "settings",
      section: `ext:${pkgName()}/fleet-settings`,
    })
  }

  function dispose() {
    ownerBridge = null
  }

  const instance = {
    state,
    apiBase,
    applyState,
    attachOwner,
    upsertCredential: (payload) => callOwner("upsert_credential", payload),
    toggleCredential: (payload) => callOwner("toggle_credential", payload),
    deleteCredential: (envName) => callOwner("delete_credential", { env_name: envName }),
    upsertNode: (payload) => callOwner("upsert_node", payload),
    quickSwapNode: (payload) => callOwner("quick_swap_node", payload),
    toggleNode: (payload) => callOwner("toggle_node", payload),
    deleteNode: (alias) => callOwner("delete_node", { alias }),
    savePreferences: (pinPerSession) =>
      callOwner("save_preferences", { pin_prompt_per_session: Boolean(pinPerSession) }),
    refreshPromptCache: () => callOwner("refresh_prompt_cache", {}),
    parseSsh: (raw) => apiPost("/parse-ssh", { raw }),
    importSshConfig: (dryRun, selectedAliases) =>
      apiPost("/import-ssh-config", {
        dry_run: Boolean(dryRun),
        ...(Array.isArray(selectedAliases) ? { selected_aliases: selectedAliases } : {}),
      }),
    probeNode: (alias) => apiPost("/probe-node", { alias }),
    bootstrapNode: (payload) => apiPost("/bootstrap-node", payload),
    syncRemoteEnv: (alias) => apiPost("/sync-remote-env", { alias }),
    openStudio,
    openSettings,
    dispose,
  }

  sharedStore = instance
  return instance
}

/**
 * Retrieve the currently active singleton Fleet store (or null after dispose).
 */
export function getFleetStore() {
  return sharedStore
}

/**
 * Dispose the singleton Fleet store on extension teardown.
 */
export function disposeFleetStore() {
  if (sharedStore) {
    sharedStore.dispose()
    sharedStore = null
  }
}
