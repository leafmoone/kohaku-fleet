/**
 * Shared reactive store and PackageUI / REST API bridge for kohaku-fleet.
 * Connects PackageUI actions with REST endpoints under /api/ext/kohaku-fleet.
 */

import { reactive, watch } from "vue"
import { openTab } from "@kohakuterrarium/ui-sdk"

import { extractApiError, normalizeColabState, normalizeFleetState } from "./utils.js"

let sharedStore = null

/**
 * Create and register the singleton Fleet store bound to a KT extension context.
 */
export function createFleetStore(kt) {
  const initial = normalizeFleetState(null)
  const state = reactive({
    colab: initial.colab,
    storage_backend: initial.storage_backend,
    pin_prompt_per_session: initial.pin_prompt_per_session,
    ssh_pubkeys: initial.ssh_pubkeys,
    credentials: initial.credentials,
    nodes: initial.nodes,
    overview: initial.overview,
    busy: false,
    error: "",
  })

  const liveOwners = new Set()
  const ownerWatchStops = new Map()
  let disposed = false

  function pkgName() {
    return kt && kt.package ? String(kt.package) : "kohaku-fleet"
  }

  function apiBase() {
    return `/api/ext/${encodeURIComponent(pkgName())}`
  }

  function applyState(rawState) {
    if (!rawState || typeof rawState !== "object") return
    const looksLikeFullFleet =
      Object.prototype.hasOwnProperty.call(rawState, "nodes") ||
      Object.prototype.hasOwnProperty.call(rawState, "credentials") ||
      Object.prototype.hasOwnProperty.call(rawState, "overview")
    if (looksLikeFullFleet) {
      const next = normalizeFleetState(rawState)
      state.colab = Object.prototype.hasOwnProperty.call(rawState, "colab")
        ? next.colab
        : state.colab
      state.storage_backend = next.storage_backend
      state.pin_prompt_per_session = next.pin_prompt_per_session
      state.ssh_pubkeys = next.ssh_pubkeys
      state.credentials = next.credentials
      state.nodes = next.nodes
      state.overview = next.overview
      return
    }
    if (Object.prototype.hasOwnProperty.call(rawState, "auth_state")) {
      state.colab = normalizeColabState(rawState)
    }
  }

  function pickLiveOwner() {
    for (const owner of liveOwners) {
      if (owner && typeof owner.call === "function") return owner
    }
    return null
  }

  function unregisterOwner(owner) {
    if (!owner) return
    liveOwners.delete(owner)
    const stop = ownerWatchStops.get(owner)
    if (stop) {
      stop()
      ownerWatchStops.delete(owner)
    }
  }

  function registerOwner(owner) {
    if (!owner) return () => {}
    if (!liveOwners.has(owner)) {
      liveOwners.add(owner)
      if (owner.state) {
        if (owner.state.value) {
          applyState(owner.state.value)
        }
        const stop = watch(
          () => owner.state.value,
          (next) => {
            if (!disposed && liveOwners.has(owner) && next) {
              applyState(next)
            }
          },
          { immediate: false },
        )
        ownerWatchStops.set(owner, stop)
      }
    } else if (owner.state && owner.state.value) {
      applyState(owner.state.value)
    }
    return () => unregisterOwner(owner)
  }

  function attachOwner(owner) {
    return registerOwner(owner)
  }

  function hasOwner() {
    return pickLiveOwner() !== null
  }

  async function callOwner(actionName, payload) {
    const owner = pickLiveOwner()
    if (!owner) {
      throw new Error(`Owner bridge unavailable for action: ${actionName}`)
    }
    state.busy = true
    state.error = ""
    try {
      const res = await owner.call(actionName, payload)
      if (disposed || !liveOwners.has(owner)) {
        const abortErr = new Error(`Stale owner bridge result ignored for action: ${actionName}`)
        abortErr.name = "AbortError"
        throw abortErr
      }
      if (res && typeof res === "object") {
        if (res.state && typeof res.state === "object") {
          applyState(res.state)
        } else {
          applyState(res)
        }
      }
      return res
    } catch (err) {
      if (err && err.name !== "AbortError") {
        state.error = extractApiError(err, actionName)
      }
      throw err
    } finally {
      state.busy = false
    }
  }

  async function apiPost(path, body) {
    state.error = ""
    let data = null
    if (kt && kt.api && typeof kt.api.post === "function") {
      const resp = await kt.api.post(path, body)
      data = resp && resp.data !== undefined ? resp.data : resp
    } else {
      const resp = await fetch(`${apiBase()}${path}`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(body),
        credentials: "same-origin",
      })
      if (!resp.ok) {
        let errDetail = ""
        try {
          const parsedErr = await resp.json()
          errDetail = (parsedErr && (parsedErr.detail || parsedErr.message)) || ""
        } catch (_jsonErr) {
          errDetail = ""
        }
        throw new Error(errDetail || `HTTP ${resp.status}`)
      }
      data = await resp.json()
    }
    if (data && typeof data === "object") {
      if (data.state && typeof data.state === "object") {
        applyState(data.state)
      } else if (path.startsWith("/colab/") && path !== "/colab/leases/exec" && data.auth_state) {
        state.colab = normalizeColabState(data)
      }
    }
    return data
  }

  async function callColabAction(ownerAction, restPath, payload) {
    if (pickLiveOwner()) {
      return callOwner(ownerAction, payload || {})
    }
    state.busy = true
    try {
      return await apiPost(restPath, payload || {})
    } catch (err) {
      state.error = extractApiError(err, ownerAction)
      throw err
    } finally {
      state.busy = false
    }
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
    disposed = true
    for (const stop of ownerWatchStops.values()) {
      stop()
    }
    ownerWatchStops.clear()
    liveOwners.clear()
  }

  const instance = {
    state,
    apiBase,
    applyState,
    attachOwner,
    registerOwner,
    unregisterOwner,
    hasOwner,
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
    colabOpenLogin: () => callColabAction("colab_open_login", "/colab/login/open", {}),
    colabFinishLogin: () => callColabAction("colab_finish_login", "/colab/login/finish", {}),
    colabCancelLogin: () => callColabAction("colab_cancel_login", "/colab/login/cancel", {}),
    colabForgetLogin: () => callColabAction("colab_forget_login", "/colab/login/forget", {}),
    colabRefreshStatus: () => callColabAction("colab_refresh_status", "/colab/status/refresh", {}),
    colabAcquire: (payload) => callColabAction("colab_acquire", "/colab/leases/acquire", payload),
    colabAdopt: (payload) => callColabAction("colab_adopt", "/colab/leases/adopt", payload),
    colabRelease: (payload) => callColabAction("colab_release", "/colab/leases/release", payload),
    colabExec: (payload) => apiPost("/colab/leases/exec", payload),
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
 * Dispose the singleton Fleet store safely without tearing down a newer store instance.
 */
export function disposeFleetStore(targetStore) {
  if (targetStore) {
    if (typeof targetStore.dispose === "function") {
      targetStore.dispose()
    }
    if (sharedStore === targetStore) {
      sharedStore = null
    }
    return
  }
  if (sharedStore) {
    sharedStore.dispose()
    sharedStore = null
  }
}
