/**
 * Pure functional utilities and domain presets for kohaku-fleet UI.
 * All helper parameters are declared explicitly with no default parameter values.
 */

export const CREDENTIAL_PRESETS = Object.freeze([
  Object.freeze({
    id: "hf",
    env_name: "HF_TOKEN",
    label: "Hugging Face",
    aliases: Object.freeze(["HUGGING_FACE_HUB_TOKEN"]),
    enabled_local: true,
    forward_to_ssh: true,
  }),
  Object.freeze({
    id: "modelscope",
    env_name: "MODELSCOPE_API_TOKEN",
    label: "ModelScope",
    aliases: Object.freeze([]),
    enabled_local: true,
    forward_to_ssh: true,
  }),
  Object.freeze({
    id: "swanlab",
    env_name: "SWANLAB_API_KEY",
    label: "SwanLab",
    aliases: Object.freeze([]),
    enabled_local: true,
    forward_to_ssh: true,
  }),
  Object.freeze({
    id: "wandb",
    env_name: "WANDB_API_KEY",
    label: "Weights & Biases",
    aliases: Object.freeze([]),
    enabled_local: true,
    forward_to_ssh: true,
  }),
  Object.freeze({
    id: "civitai",
    env_name: "CIVITAI_API_KEY",
    label: "Civitai",
    aliases: Object.freeze([]),
    enabled_local: true,
    forward_to_ssh: true,
  }),
  Object.freeze({
    id: "github",
    env_name: "GITHUB_TOKEN",
    label: "GitHub",
    aliases: Object.freeze(["GH_TOKEN"]),
    enabled_local: true,
    forward_to_ssh: true,
  }),
])

const ENV_NAME_RE = /^[A-Za-z_][A-Za-z0-9_]*$/

/**
 * Validate whether an environment variable name is a safe POSIX identifier.
 */
export function isValidEnvName(rawName) {
  if (typeof rawName !== "string") return false
  return ENV_NAME_RE.test(rawName.trim())
}

/**
 * Parse a comma- or whitespace-separated alias string into unique valid env names.
 */
export function parseAliasesInput(rawText) {
  if (typeof rawText !== "string" || !rawText.trim()) return []
  const seen = new Set()
  const out = []
  for (const token of rawText.split(/[\s,;]+/)) {
    const clean = token.trim()
    if (clean && isValidEnvName(clean) && !seen.has(clean)) {
      seen.add(clean)
      out.push(clean)
    }
  }
  return out
}

/**
 * Normalize raw Colab state payload into predictable dashboard and lease fields.
 */
export function normalizeColabState(raw) {
  const src = raw && typeof raw === "object" ? raw : {}
  const q = src.quota && typeof src.quota === "object" ? src.quota : {}
  const authStates = new Set(["unauthenticated", "logging_in", "authenticated", "error"])
  const tiers = new Set(["unknown", "free", "pro", "pro_plus", "payg"])
  const authState =
    typeof src.auth_state === "string" && authStates.has(src.auth_state.trim())
      ? src.auth_state.trim()
      : "unauthenticated"
  const tier =
    typeof q.tier === "string" && tiers.has(q.tier.trim()) ? q.tier.trim() : "unknown"

  const toFiniteOrNull = (val) => {
    if (val === null || val === undefined || val === "") return null
    const num = Number(val)
    return Number.isFinite(num) && num >= 0 ? num : null
  }

  const leases = Array.isArray(src.leases)
    ? src.leases
        .filter((item) => item && typeof item === "object")
        .map((item) => ({
          lease_id: typeof item.lease_id === "string" ? item.lease_id : "",
          alias: typeof item.alias === "string" ? item.alias : "colab",
          requested_gpu: typeof item.requested_gpu === "string" ? item.requested_gpu : "T4",
          actual_gpu: typeof item.actual_gpu === "string" ? item.actual_gpu : "",
          vram_total_mb:
            item.vram_total_mb !== null && item.vram_total_mb !== undefined
              ? Number(item.vram_total_mb)
              : null,
          state: typeof item.state === "string" ? item.state : "allocating",
          transport: typeof item.transport === "string" ? item.transport : "kernel",
          ssh_ready: Boolean(item.ssh_ready),
          high_mem: Boolean(item.high_mem),
          adopted: Boolean(item.adopted),
          created_at: typeof item.created_at === "string" ? item.created_at : "",
          updated_at: typeof item.updated_at === "string" ? item.updated_at : "",
          last_error: typeof item.last_error === "string" ? item.last_error : "",
        }))
    : []

  const externalRuntimes = Array.isArray(src.external_runtimes)
    ? src.external_runtimes
        .filter((item) => item && typeof item === "object" && typeof item.endpoint === "string" && item.endpoint)
        .map((item) => ({
          endpoint: item.endpoint,
          accelerator: typeof item.accelerator === "string" ? item.accelerator : "",
          variant: typeof item.variant === "string" ? item.variant : "",
          shape: typeof item.shape === "string" ? item.shape : "",
        }))
    : []

  return {
    enabled: src.enabled !== false,
    auth_state: authState,
    gpu_options: Array.isArray(src.gpu_options) ? src.gpu_options : [],
    account_hint: typeof src.account_hint === "string" ? src.account_hint : "",
    last_error: typeof src.last_error === "string" ? src.last_error : "",
    quota: {
      tier,
      balance_cu: toFiniteOrNull(q.balance_cu),
      burn_rate_cu_per_hour: toFiniteOrNull(q.burn_rate_cu_per_hour),
      active_assignments: toFiniteOrNull(q.active_assignments),
      estimated_hours_left: toFiniteOrNull(q.estimated_hours_left),
      source: typeof q.source === "string" && q.source ? q.source : "none",
      observed_at: typeof q.observed_at === "string" ? q.observed_at : "",
      stale: Boolean(q.stale),
    },
    leases,
    external_runtimes: externalRuntimes,
  }
}

/**
 * Format Colab compute units, burn rate, and remaining runtime estimate concisely.
 */
export function formatColabComputeUnits(value, unitSuffix) {
  if (value === null || value === undefined || !Number.isFinite(Number(value))) {
    return "--"
  }
  const num = Number(value)
  return unitSuffix ? `${num.toFixed(2)} ${unitSuffix}` : num.toFixed(2)
}

/**
 * Format estimated hours remaining (e.g. 17.5 h) or "--" when idle/unknown.
 */
export function formatColabHoursLeft(hoursValue, unitSuffix) {
  if (hoursValue === null || hoursValue === undefined || !Number.isFinite(Number(hoursValue))) {
    return "--"
  }
  const num = Number(hoursValue)
  if (num < 0) return "--"
  return unitSuffix ? `${num.toFixed(1)} ${unitSuffix}` : num.toFixed(1)
}

/**
 * Map a Colab lease state string to a semantic badge tone ("ok" | "warn" | "danger" | "info" | "muted").
 */
export function resolveColabLeaseTone(rawState) {
  const s = typeof rawState === "string" ? rawState.trim().toLowerCase() : ""
  if (s === "ready" || s === "kernel_ready") return "ok"
  if (s === "allocating" || s === "verifying") return "info"
  if (s === "release_pending") return "warn"
  if (s === "failed") return "danger"
  return "muted"
}

/**
 * Normalize backend PackageUI state into a predictable structure.
 */
export function normalizeFleetState(raw) {
  const src = raw && typeof raw === "object" ? raw : {}
  const ov = src.overview && typeof src.overview === "object" ? src.overview : {}
  const nodes = Array.isArray(src.nodes) ? src.nodes : []
  const credentials = Array.isArray(src.credentials) ? src.credentials : []
  const sshPubkeys = Array.isArray(src.ssh_pubkeys) ? src.ssh_pubkeys : []

  return {
    colab: normalizeColabState(src.colab),
    storage_backend: src.storage_backend === "keychain" ? "keychain" : "file",
    pin_prompt_per_session: src.pin_prompt_per_session !== false,
    ssh_pubkeys: sshPubkeys,
    credentials,
    nodes,
    overview: {
      active_node_count: Number(ov.active_node_count) || 0,
      total_node_count: Number(ov.total_node_count) || nodes.length,
      primary_alias: typeof ov.primary_alias === "string" ? ov.primary_alias : "",
      active_cred_count: Number(ov.active_cred_count) || 0,
      prompt_preview: typeof ov.prompt_preview === "string" ? ov.prompt_preview : "",
    },
  }
}

/**
 * Sort nodes with Primary first, Active next, then alphabetical by alias.
 */
export function sortNodesForDisplay(nodes) {
  if (!Array.isArray(nodes)) return []
  return nodes.slice().sort((a, b) => {
    const aPrim = a && a.is_primary ? 1 : 0
    const bPrim = b && b.is_primary ? 1 : 0
    if (aPrim !== bPrim) return bPrim - aPrim
    const aAct = a && a.active ? 1 : 0
    const bAct = b && b.active ? 1 : 0
    if (aAct !== bAct) return bAct - aAct
    return String((a && a.alias) || "").localeCompare(String((b && b.alias) || ""))
  })
}

/**
 * Filter nodes by category ("all" | "active") and search query.
 */
export function filterNodes(nodes, filterKind, searchQuery) {
  const sorted = sortNodesForDisplay(nodes)
  const q = typeof searchQuery === "string" ? searchQuery.trim().toLowerCase() : ""
  return sorted.filter((node) => {
    if (!node || typeof node !== "object") return false
    if (filterKind === "active" && !node.active) return false
    if (!q) return true
    const hay = [
      node.alias,
      node.host,
      node.user,
      node.gpu_label,
      node.last_gpu_summary,
      node.workdir,
      node.note,
    ]
      .filter((v) => typeof v === "string" && v)
      .join(" ")
      .toLowerCase()
    return hay.includes(q)
  })
}

/**
 * Map a node's last_status string to a semantic CSS tone ("ok" | "warn" | "danger" | "muted").
 */
export function resolveNodeStatusTone(lastStatus) {
  const s = typeof lastStatus === "string" ? lastStatus.trim().toLowerCase() : ""
  if (s === "online") return "ok"
  if (s === "auth_needed") return "warn"
  if (s === "offline") return "danger"
  return "muted"
}

/**
 * Format compact dock ratio for v2-dock ("active/total"), or empty string when no nodes exist.
 */
export function formatCompactFleetDockBadge(overview) {
  if (!overview || typeof overview !== "object") return ""
  const total = Number(overview.total_node_count ?? overview.node_count) || 0
  if (total <= 0) return ""
  const active = Number(overview.active_node_count) || 0
  return `${active}/${total}`
}

/**
 * Build the compact statusbar headline, e.g. "Fleet - gpu-daily-1 +1 - 3 Keys" or "Fleet - Idle".
 */
export function formatDockHeadline(overview, idleLabel, keysUnit) {
  if (!overview || typeof overview !== "object") return `Fleet · ${idleLabel}`
  const activeCount = Number(overview.active_node_count) || 0
  const credCount = Number(overview.active_cred_count) || 0
  const primary = typeof overview.primary_alias === "string" ? overview.primary_alias.trim() : ""

  if (activeCount === 0 && credCount === 0) {
    return `Fleet · ${idleLabel}`
  }

  const parts = ["Fleet"]
  if (primary) {
    const extra = activeCount > 1 ? ` +${activeCount - 1}` : ""
    parts.push(`${primary}${extra}`)
  } else if (activeCount > 0) {
    parts.push(`${activeCount}`)
  }
  if (credCount > 0) {
    parts.push(`${credCount} ${keysUnit}`)
  }
  return parts.join(" · ")
}

/**
 * Extract a clear error message from an Axios/fetch/owner error.
 */
export function extractApiError(err, fallbackText) {
  if (!err) return fallbackText
  if (typeof err === "string" && err.trim()) return err.trim()
  if (err.response && err.response.data) {
    if (typeof err.response.data.detail === "string" && err.response.data.detail.trim()) {
      return err.response.data.detail.trim()
    }
    if (typeof err.response.data.message === "string" && err.response.data.message.trim()) {
      return err.response.data.message.trim()
    }
  }
  if (typeof err.message === "string" && err.message.trim()) return err.message.trim()
  return fallbackText
}
