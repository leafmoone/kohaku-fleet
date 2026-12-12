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
    ownerStatus: "absent",
    ownerError: "",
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

  function unwrapOwnerRef(maybeRef) {
    if (maybeRef && typeof maybeRef === "object" && "value" in maybeRef) {
      return maybeRef.value
    }
    return maybeRef
  }

  function readOwnerMeta(owner) {
    if (!owner) {
      return { status: "absent", error: "" }
    }
    const rawStatus = unwrapOwnerRef(owner.status)
    const rawError = unwrapOwnerRef(owner.error)
    const error = typeof rawError === "string" ? rawError.trim() : ""
    if (
      rawStatus === "loading" ||
      rawStatus === "ready" ||
      rawStatus === "error" ||
      rawStatus === "absent"
    ) {
      return { status: rawStatus, error }
    }
    if (error) {
      return { status: "error", error }
    }
    if (unwrapOwnerRef(owner.state)) {
      return { status: "ready", error: "" }
    }
    return { status: "absent", error: "" }
  }

  function syncOwnerMeta(preferredOwner) {
    if (disposed || liveOwners.size === 0) {
      state.ownerStatus = "absent"
      state.ownerError = ""
      return
    }
    if (preferredOwner && liveOwners.has(preferredOwner)) {
      const meta = readOwnerMeta(preferredOwner)
      if (meta.status === "ready" && !meta.error) {
        state.ownerStatus = "ready"
        state.ownerError = ""
        return
      }
      if (meta.status === "error" || meta.error) {
        state.ownerStatus = meta.status === "absent" ? "absent" : "error"
        state.ownerError = meta.error
        return
      }
      if (meta.status === "loading") {
        const hasOtherReady = Array.from(liveOwners).some((other) => {
          if (other === preferredOwner) return false
          const otherMeta = readOwnerMeta(other)
          return otherMeta.status === "ready" && !otherMeta.error
        })
        state.ownerStatus = hasOtherReady ? "ready" : "loading"
        state.ownerError = ""
        return
      }
    }
    const owners = Array.from(liveOwners)
    let fallbackStatus = "absent"
    for (let i = owners.length - 1; i >= 0; i -= 1) {
      const meta = readOwnerMeta(owners[i])
      if (meta.status === "error" || meta.error) {
        state.ownerStatus = meta.status === "absent" ? "absent" : "error"
        state.ownerError = meta.error
        return
      }
      if (meta.status === "ready") {
        state.ownerStatus = "ready"
        state.ownerError = ""
        return
      }
      if (meta.status === "loading") {
        fallbackStatus = "loading"
      }
    }
    state.ownerStatus = fallbackStatus
    state.ownerError = ""
  }

  function unregisterOwner(owner) {
    if (!owner) return
    liveOwners.delete(owner)
    const stop = ownerWatchStops.get(owner)
    if (stop) {
      stop()
      ownerWatchStops.delete(owner)
    }
    syncOwnerMeta(null)
  }

  function registerOwner(owner) {
    if (!owner) return () => {}
    if (!liveOwners.has(owner)) {
      liveOwners.add(owner)
      const initialState = unwrapOwnerRef(owner.state)
      if (initialState) {
        applyState(initialState)
      }
      syncOwnerMeta(owner)
      const stop = watch(
        () => [
          unwrapOwnerRef(owner.state),
          unwrapOwnerRef(owner.status),
          unwrapOwnerRef(owner.error),
        ],
        ([nextState]) => {
          if (!disposed && liveOwners.has(owner)) {
            if (nextState) {
              applyState(nextState)
            }
            syncOwnerMeta(owner)
          }
        },
        { immediate: false },
      )
      ownerWatchStops.set(owner, stop)
    } else {
      const currentState = unwrapOwnerRef(owner.state)
      if (currentState) {
        applyState(currentState)
      }
      syncOwnerMeta(owner)
    }
    return () => unregisterOwner(owner)
  }

  async function refreshOwnerState() {
    if (disposed) return null
    const refreshable = Array.from(liveOwners).filter(
      (owner) => owner && typeof owner.refresh === "function",
    )
    if (refreshable.length === 0) {
      syncOwnerMeta(null)
      return null
    }
    state.ownerStatus = "loading"
    state.ownerError = ""
    let caughtError = null
    const results = await Promise.allSettled(
      refreshable.map((owner) => Promise.resolve(owner.refresh())),
    )
    if (disposed) return null
    for (const item of results) {
      if (item.status === "rejected" && !caughtError) {
        caughtError = item.reason
      } else if (item.status === "fulfilled" && item.value && typeof item.value === "object") {
        applyState(item.value)
      }
    }
    for (const owner of refreshable) {
      const nextState = unwrapOwnerRef(owner.state)
      if (nextState && typeof nextState === "object") {
        applyState(nextState)
      }
    }
    syncOwnerMeta(null)
    if (caughtError && !state.ownerError) {
      state.ownerStatus = "error"
      state.ownerError = extractApiError(caughtError, "Refresh failed")
    }
    return state.ownerError ? null : state.overview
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
    refreshOwnerState,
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
