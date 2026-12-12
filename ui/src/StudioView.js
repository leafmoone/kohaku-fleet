/**
 * Main Fleet & Vault Studio ("fleet-studio") for kohaku-fleet.
 *
 * Four clean, minimal tabs:
 * - SSH Fleet (All / Active filter + search, universal host cards with Active, Primary,
 *   Quick Swap, Bootstrap Key, Probe GPU, Sync Env File, Edit, Delete, and ~/.ssh/config import)
 * - Colab Pool (local browser login binding, CU quota KPIs, GPU acquire/verify, inline exec, release)
 * - Credential Vault (platform quick presets, masked secrets, Local os.environ & Forward to SSH toggles)
 * - Agent Prompt Preview (~50-token prompt preview with zero plaintext secrets + KV Cache pin toggle)
 */

import { computed, defineComponent, h, onBeforeUnmount, reactive, ref } from "vue"
import { confirm, notify, useLocale, useOwner } from "@kohakuterrarium/ui-sdk"

import { createColabPanel } from "./ColabPanel.js"
import { translateFleetText } from "./i18n.js"
import {
  BootstrapNodeModal,
  ImportSshConfigModal,
  NodeEditorModal,
  QuickSwapModal,
} from "./NodeModals.js"
import {
  CREDENTIAL_PRESETS,
  extractApiError,
  filterNodes,
  isValidEnvName,
  parseAliasesInput,
  resolveNodeStatusTone,
} from "./utils.js"

function iconPlus() {
  return h(
    "svg",
    {
      viewBox: "0 0 24 24",
      width: "13",
      height: "13",
      fill: "none",
      stroke: "currentColor",
      "stroke-width": "2",
      "stroke-linecap": "round",
      "stroke-linejoin": "round",
      "aria-hidden": "true",
    },
    [
      h("line", { x1: "12", y1: "5", x2: "12", y2: "19" }),
      h("line", { x1: "5", y1: "12", x2: "19", y2: "12" }),
    ],
  )
}

function iconKey() {
  return h(
    "svg",
    {
      viewBox: "0 0 24 24",
      width: "12",
      height: "12",
      fill: "none",
      stroke: "currentColor",
      "stroke-width": "2",
      "stroke-linecap": "round",
      "stroke-linejoin": "round",
      "aria-hidden": "true",
    },
    [
      h("path", { d: "M21 2l-2 2m-7.61 7.61a5.5 5.5 0 1 1-7.778 7.778 5.5 5.5 0 0 1 7.777-7.777zm0 0L15.5 7.5m0 0l3 3L22 7l-3-3m-3.5 3.5L19 4" }),
    ],
  )
}

export function createStudioView(store) {
  return defineComponent({
    name: "KohakuFleetStudioView",
    setup() {
      const owner = useOwner()
      const unregisterOwner = store.registerOwner(owner)
      let locale = ref("en")
      try {
        locale = useLocale()
      } catch (_err) {
        locale = ref("en")
      }
      const tr = (key, params) => translateFleetText(locale.value, key, params)

      const activeTab = ref("nodes")
      const nodeFilter = ref("all")
      const nodeSearch = ref("")

      const nodeModalOpen = ref(false)
      const editingNode = ref(null)
      const swapTarget = ref(null)
      const bootstrapTarget = ref(null)
      const importModalOpen = ref(false)
      const nodeActionBusy = reactive(new Set())
      const credentialSearch = ref("")

      const credEnvName = ref("HF_TOKEN")
      const credLabel = ref("Hugging Face")
      const credAliases = ref("HUGGING_FACE_HUB_TOKEN")
      const credSecret = ref("")
      const credLocal = ref(true)
      const credForward = ref(true)
      const credError = ref("")

      const renderColabTab = createColabPanel(store, owner, tr)

      onBeforeUnmount(() => {
        unregisterOwner()
      })

      const visibleNodes = computed(() =>
        filterNodes(store.state.nodes, nodeFilter.value, nodeSearch.value),
      )

      const visibleCredentials = computed(() => {
        const needle = credentialSearch.value.trim().toLowerCase()
        if (!needle) return store.state.credentials
        return store.state.credentials.filter(({ env_name, label, aliases }) =>
          [env_name, label, ...(aliases || [])].some((field) =>
            String(field || "").toLowerCase().includes(needle),
          ),
        )
      })

      function statusLabel(lastStatus) {
        const s = typeof lastStatus === "string" ? lastStatus.trim().toLowerCase() : ""
        if (s === "online") return tr("nodes.statusOnline", {})
        if (s === "auth_needed") return tr("nodes.statusAuth", {})
        if (s === "offline") return tr("nodes.statusOffline", {})
        return tr("nodes.statusUnknown", {})
      }

      function renderOwnerLoadingBanner(testId) {
        if (store.state.ownerStatus !== "loading") return null
        return h(
          "div",
          { class: "kfl-info-banner", role: "status", "data-testid": testId },
          tr("owner.loadingHint", {}),
        )
      }

      function renderOwnerErrorBanner(testId, refreshTestId) {
        if (!store.state.ownerError && store.state.ownerStatus !== "error") return null
        const detail = store.state.ownerError || tr("owner.loadErrorFallback", {})
        return h(
          "div",
          {
            class: "kfl-error-banner kfl-error-banner--row",
            role: "alert",
            "data-testid": testId,
          },
          [
            h("span", null, tr("owner.loadErrorTitle", { detail })),
            h(
              "button",
              {
                type: "button",
                class: "kfl-btn kfl-btn--xs",
                disabled: store.state.ownerStatus === "loading",
                "data-testid": refreshTestId,
                onClick: () => void store.refreshOwnerState(),
              },
              tr("owner.refreshBtn", {}),
            ),
          ],
        )
      }

      function applyPreset(preset) {
        credError.value = ""
        credSecret.value = ""
        if (!preset) {
          credEnvName.value = ""
          credLabel.value = ""
          credAliases.value = ""
          credLocal.value = true
          credForward.value = true
          return
        }
        credEnvName.value = preset.env_name
        credLabel.value = preset.label
        credAliases.value = preset.aliases.join(", ")
        credLocal.value = preset.enabled_local
        credForward.value = preset.forward_to_ssh
      }

      function loadCredForEdit(cred) {
        credError.value = ""
        credEnvName.value = cred.env_name || ""
        credLabel.value = cred.label || cred.env_name || ""
        credAliases.value = Array.isArray(cred.aliases) ? cred.aliases.join(", ") : ""
        credSecret.value = ""
        credLocal.value = Boolean(cred.enabled_local)
        credForward.value = Boolean(cred.forward_to_ssh)
      }

      async function handleSaveCredential() {
        credError.value = ""
        const env = credEnvName.value.trim()
        if (!isValidEnvName(env)) {
          credError.value = tr("creds.errEnvName", {})
          return
        }
        const secret = credSecret.value.trim()
        credSecret.value = ""
        try {
          await store.upsertCredential({
            env_name: env,
            label: credLabel.value.trim() || env,
            aliases: parseAliasesInput(credAliases.value),
            enabled_local: Boolean(credLocal.value),
            forward_to_ssh: Boolean(credForward.value),
            ...(secret ? { secret_value: secret } : {}),
          })
          notify(tr("toast.saved", {}), "success")
        } catch (err) {
          credError.value = extractApiError(err, "Save credential failed")
        }
      }

      async function handleToggleCredential(envName, patch) {
        try {
          await store.toggleCredential({ env_name: envName, ...patch })
        } catch (err) {
          notify(extractApiError(err, "Toggle credential failed"), "error")
        }
      }

      async function handleDeleteCredential(envName) {
        const ok = await confirm(`Delete credential ${envName}?`, envName, {})
        if (!ok) return
        try {
          await store.deleteCredential(envName)
          notify(tr("toast.deleted", { name: envName }), "success")
        } catch (err) {
          notify(extractApiError(err, "Delete credential failed"), "error")
        }
      }

      async function handleToggleNode(alias, patch) {
        try {
          await store.toggleNode({ alias, ...patch })
        } catch (err) {
          notify(extractApiError(err, "Toggle host failed"), "error")
        }
      }

      async function handleProbeNode(alias) {
        const key = `probe:${alias}`
        if (nodeActionBusy.has(key)) return
        nodeActionBusy.add(key)
        try {
          const res = await store.probeNode(alias)
          if (res && res.ok) {
            notify(
              tr("toast.probedOk", { alias, gpu: res.gpu_summary || "OK" }),
              "success",
            )
          } else {
            notify(
              tr("toast.probedFail", { alias, detail: (res && res.detail) || "Offline" }),
              "warning",
            )
          }
        } catch (err) {
          notify(extractApiError(err, "Probe failed"), "error")
        } finally {
          nodeActionBusy.delete(key)
        }
      }

      async function handleSyncEnv(alias) {
        const key = `sync:${alias}`
        if (nodeActionBusy.has(key)) return
        nodeActionBusy.add(key)
        try {
          const res = await store.syncRemoteEnv(alias)
          const count = res && Array.isArray(res.synced_vars) ? res.synced_vars.length : 0
          if (res && res.ok) {
            notify(tr("toast.envSynced", { count, alias }), "success")
          } else {
            notify((res && res.detail) || "Sync failed", "warning")
          }
        } catch (err) {
          notify(extractApiError(err, "Sync env failed"), "error")
        } finally {
          nodeActionBusy.delete(key)
        }
      }

      async function handleDeleteNode(alias) {
        const ok = await confirm(`Delete SSH host "${alias}"?`, alias, {})
        if (!ok) return
        try {
          await store.deleteNode(alias)
          notify(tr("toast.deleted", { name: alias }), "success")
        } catch (err) {
          notify(extractApiError(err, "Delete host failed"), "error")
        }
      }

      async function handlePinToggle() {
        try {
          await store.savePreferences(!store.state.pin_prompt_per_session)
          notify(tr("toast.saved", {}), "success")
        } catch (err) {
          notify(extractApiError(err, "Save preference failed"), "error")
        }
      }

      async function handleRefreshPrompt() {
        try {
          await store.refreshPromptCache()
          notify(tr("toast.promptRefreshed", {}), "success")
        } catch (err) {
          notify(extractApiError(err, "Refresh failed"), "error")
        }
      }

      function renderNodesTab() {
        const filters = [
          { id: "all", label: tr("nodes.filterAll", {}) },
          { id: "active", label: tr("nodes.filterActive", {}) },
        ]
        return h("div", { class: "kfl-pane", "data-testid": "kfl-pane-nodes" }, [
          h("div", { class: "kfl-filter-bar" }, [
            h(
              "div",
              { class: "kfl-segmented" },
              filters.map((f) =>
                h(
                  "button",
                  {
                    key: f.id,
                    type: "button",
                    class: ["kfl-seg-btn", nodeFilter.value === f.id ? "kfl-seg-btn--active" : ""],
                    "data-testid": `kfl-filter-${f.id}`,
                    onClick: () => {
                      nodeFilter.value = f.id
                    },
                  },
                  f.label,
                ),
              ),
            ),
            h("input", {
              type: "search",
              class: "kfl-input kfl-input--sm kfl-search-box",
              value: nodeSearch.value,
              placeholder: tr("nodes.searchPlaceholder", {}),
              "data-testid": "kfl-node-search",
              onInput: (ev) => {
                nodeSearch.value = ev.target.value
              },
            }),
          ]),
          visibleNodes.value.length === 0
            ? store.state.nodes.length === 0 && store.state.ownerStatus === "loading"
              ? h(
                  "div",
                  { class: "kfl-empty-panel", role: "status", "data-testid": "kfl-nodes-loading" },
                  tr("owner.loadingHint", {}),
                )
              : store.state.nodes.length === 0 &&
                  (store.state.ownerError || store.state.ownerStatus === "error")
                ? renderOwnerErrorBanner("kfl-nodes-error", "kfl-nodes-refresh-btn")
                : h("div", { class: "kfl-empty-panel", "data-testid": "kfl-nodes-empty" }, tr("nodes.empty", {}))
            : h(
                "div",
                { class: "kfl-node-grid", "data-testid": "kfl-node-grid" },
                visibleNodes.value.map((node) => {
                  const tone = resolveNodeStatusTone(node.last_status)
                  const probing = nodeActionBusy.has(`probe:${node.alias}`)
                  const syncing = nodeActionBusy.has(`sync:${node.alias}`)
                  return h(
                    "article",
                    {
                      key: node.alias,
                      class: ["kfl-node-card", node.active ? "kfl-node-card--active" : ""],
                      "data-testid": `kfl-node-card-${node.alias}`,
                    },
                    [
                      h("header", { class: "kfl-node-head" }, [
                        h("div", { class: "kfl-node-title-row" }, [
                          h("span", { class: ["kfl-dot", `kfl-dot--${tone}`] }),
                          h("strong", { class: "kfl-node-alias" }, node.alias),
                          node.is_primary
                            ? h("span", { class: "kfl-badge kfl-badge--primary" }, tr("nodes.badgePrimary", {}))
                            : null,
                          node.has_saved_password || node.password_auth
                            ? h(
                                "span",
                                {
                                  class: "kfl-badge kfl-badge--vault",
                                  "data-testid": `kfl-node-vault-badge-${node.alias}`,
                                },
                                [iconKey(), h("span", null, tr("studio.vaultPasswordBadge", {}))],
                              )
                            : null,
                        ]),
                        h("span", { class: ["kfl-badge", `kfl-badge--${tone}`] }, statusLabel(node.last_status)),
                      ]),
                      h("div", { class: "kfl-node-details" }, [
                        h("div", { class: "kfl-mono" }, `${node.user}@${node.host}:${node.port}`),
                        node.gpu_label || node.last_gpu_summary
                          ? h(
                              "div",
                              { class: "kfl-node-gpu" },
                              node.last_gpu_summary || node.gpu_label,
                            )
                          : null,
                        node.workdir
                          ? h("div", { class: "kfl-mono kfl-muted" }, `workdir: ${node.workdir}`)
                          : null,
                        node.note ? h("div", { class: "kfl-muted" }, node.note) : null,
                      ]),
                      h("div", { class: "kfl-node-actions" }, [
                        h("label", { class: "kfl-checkbox-label" }, [
                          h("input", {
                            type: "checkbox",
                            checked: Boolean(node.active),
                            disabled: store.state.busy,
                            "data-testid": `kfl-node-toggle-active-${node.alias}`,
                            onChange: () => void handleToggleNode(node.alias, { active: !node.active }),
                          }),
                          h("span", null, tr("nodes.actionActive", {})),
                        ]),
                        h(
                          "button",
                          {
                            type: "button",
                            class: ["kfl-btn kfl-btn--xs", node.is_primary ? "kfl-btn--active" : ""],
                            disabled: store.state.busy,
                            "data-testid": `kfl-node-primary-${node.alias}`,
                            onClick: () =>
                              void handleToggleNode(node.alias, {
                                active: true,
                                is_primary: !node.is_primary,
                              }),
                          },
                          tr("nodes.actionPrimary", {}),
                        ),
                        h(
                          "button",
                          {
                            type: "button",
                            class: "kfl-btn kfl-btn--xs kfl-btn--primary",
                            "data-testid": `kfl-node-swap-${node.alias}`,
                            onClick: () => {
                              swapTarget.value = node
                            },
                          },
                          tr("nodes.actionSwap", {}),
                        ),
                        h(
                          "button",
                          {
                            type: "button",
                            class: "kfl-btn kfl-btn--xs",
                            "data-testid": `kfl-node-bootstrap-${node.alias}`,
                            onClick: () => {
                              bootstrapTarget.value = node
                            },
                          },
                          tr("nodes.actionBootstrap", {}),
                        ),
                        h(
                          "button",
                          {
                            type: "button",
                            class: "kfl-btn kfl-btn--xs",
                            disabled: probing,
                            "data-testid": `kfl-node-probe-${node.alias}`,
                            onClick: () => void handleProbeNode(node.alias),
                          },
                          tr("nodes.actionProbe", {}),
                        ),
                        h(
                          "button",
                          {
                            type: "button",
                            class: "kfl-btn kfl-btn--xs",
                            disabled: syncing,
                            "data-testid": `kfl-node-sync-env-${node.alias}`,
                            onClick: () => void handleSyncEnv(node.alias),
                          },
                          tr("nodes.actionSyncEnv", {}),
                        ),
                        h(
                          "button",
                          {
                            type: "button",
                            class: "kfl-btn kfl-btn--xs",
                            "data-testid": `kfl-node-edit-${node.alias}`,
                            onClick: () => {
                              editingNode.value = node
                              nodeModalOpen.value = true
                            },
                          },
                          tr("nodes.actionEdit", {}),
                        ),
                        h(
                          "button",
                          {
                            type: "button",
                            class: "kfl-btn kfl-btn--xs kfl-btn--danger",
                            disabled: store.state.busy,
                            "data-testid": `kfl-node-delete-${node.alias}`,
                            onClick: () => void handleDeleteNode(node.alias),
                          },
                          tr("nodes.actionDelete", {}),
                        ),
                      ]),
                    ],
                  )
                }),
              ),
        ])
      }

      function renderCredentialsTab() {
        return h("div", { class: "kfl-pane", "data-testid": "kfl-pane-credentials" }, [
          h("div", { class: "kfl-preset-bar" }, [
            h("span", { class: "kfl-label" }, tr("creds.presetsLabel", {})),
            ...CREDENTIAL_PRESETS.map((p) =>
              h(
                "button",
                {
                  key: p.id,
                  type: "button",
                  class: ["kfl-chip", credEnvName.value === p.env_name ? "kfl-chip--active" : ""],
                  "data-testid": `kfl-preset-${p.id}`,
                  onClick: () => applyPreset(p),
                },
                `${p.label} (${p.env_name})`,
              ),
            ),
            h(
              "button",
              {
                type: "button",
                class: "kfl-chip",
                "data-testid": "kfl-preset-custom",
                onClick: () => applyPreset(null),
              },
              tr("creds.presetCustom", {}),
            ),
          ]),

          h("section", { class: "kfl-cred-editor", "data-testid": "kfl-cred-editor" }, [
            credError.value ? h("div", { class: "kfl-error-banner" }, credError.value) : null,
            h("div", { class: "kfl-form-grid" }, [
              h("label", { class: "kfl-field" }, [
                h("span", { class: "kfl-label" }, tr("creds.envName", {})),
                h("input", {
                  type: "text",
                  class: "kfl-input kfl-mono",
                  value: credEnvName.value,
                  "data-testid": "kfl-cred-env-name",
                  onInput: (ev) => {
                    credEnvName.value = ev.target.value
                  },
                }),
              ]),
              h("label", { class: "kfl-field" }, [
                h("span", { class: "kfl-label" }, tr("creds.label", {})),
                h("input", {
                  type: "text",
                  class: "kfl-input",
                  value: credLabel.value,
                  "data-testid": "kfl-cred-label",
                  onInput: (ev) => {
                    credLabel.value = ev.target.value
                  },
                }),
              ]),
              h("label", { class: "kfl-field" }, [
                h("span", { class: "kfl-label" }, tr("creds.aliases", {})),
                h("input", {
                  type: "text",
                  class: "kfl-input kfl-mono",
                  value: credAliases.value,
                  "data-testid": "kfl-cred-aliases",
                  onInput: (ev) => {
                    credAliases.value = ev.target.value
                  },
                }),
              ]),
              h("label", { class: "kfl-field" }, [
                h("span", { class: "kfl-label" }, tr("creds.secretValue", {})),
                h("input", {
                  type: "password",
                  autocomplete: "off",
                  class: "kfl-input",
                  value: credSecret.value,
                  placeholder: tr("creds.secretPlaceholder", {}),
                  "data-testid": "kfl-cred-secret",
                  onInput: (ev) => {
                    credSecret.value = ev.target.value
                  },
                }),
              ]),
            ]),
            h("div", { class: "kfl-cred-editor-foot" }, [
              h("div", { class: "kfl-inline-checks" }, [
                h("label", { class: "kfl-checkbox-label" }, [
                  h("input", {
                    type: "checkbox",
                    checked: credLocal.value,
                    "data-testid": "kfl-cred-local",
                    onChange: (ev) => {
                      credLocal.value = Boolean(ev.target.checked)
                    },
                  }),
                  h("span", null, tr("creds.enableLocal", {})),
                ]),
                h("label", { class: "kfl-checkbox-label" }, [
                  h("input", {
                    type: "checkbox",
                    checked: credForward.value,
                    "data-testid": "kfl-cred-forward",
                    onChange: (ev) => {
                      credForward.value = Boolean(ev.target.checked)
                    },
                  }),
                  h("span", null, tr("creds.forwardSsh", {})),
                ]),
              ]),
              h(
                "button",
                {
                  type: "button",
                  class: "kfl-btn kfl-btn--sm kfl-btn--primary",
                  disabled: store.state.busy,
                  "data-testid": "kfl-cred-save",
                  onClick: () => void handleSaveCredential(),
                },
                tr("creds.saveBtn", {}),
              ),
            ]),
          ]),

          h("input", {
            type: "search",
            class: "kfl-input kfl-input--sm kfl-search-box",
            value: credentialSearch.value,
            placeholder: tr("creds.searchPlaceholder", {}),
            "aria-label": tr("creds.searchPlaceholder", {}),
            "data-testid": "kfl-cred-search",
            onInput: (event) => {
              credentialSearch.value = event.target.value
            },
          }),
          store.state.credentials.length === 0
            ? store.state.ownerStatus === "loading"
              ? h(
                  "div",
                  { class: "kfl-empty-panel", role: "status", "data-testid": "kfl-creds-loading" },
                  tr("owner.loadingHint", {}),
                )
              : store.state.ownerError || store.state.ownerStatus === "error"
                ? renderOwnerErrorBanner("kfl-creds-error", "kfl-creds-refresh-btn")
                : h("div", { class: "kfl-empty-panel", "data-testid": "kfl-creds-empty" }, tr("creds.empty", {}))
            : visibleCredentials.value.length === 0
              ? h("div", { class: "kfl-empty-panel", "data-testid": "kfl-creds-no-match" }, tr("creds.noMatch", {}))
              : h(
                  "div",
                  { class: "kfl-cred-list", "data-testid": "kfl-cred-list" },
                  visibleCredentials.value.map((cred) =>
                    h("article", { key: cred.env_name, class: "kfl-cred-card", "data-testid": `kfl-cred-card-${cred.env_name}` }, [
                      h("div", { class: "kfl-cred-main" }, [
                        h("div", { class: "kfl-cred-head" }, [
                          h("strong", { class: "kfl-mono" }, cred.env_name),
                          h("span", { class: "kfl-muted" }, cred.label || ""),
                          h(
                            "span",
                            { class: ["kfl-badge", cred.has_secret ? "kfl-badge--ok" : "kfl-badge--warn"] },
                            cred.has_secret ? cred.masked_value || "****" : tr("creds.noSecret", {}),
                          ),
                        ]),
                        Array.isArray(cred.aliases) && cred.aliases.length > 0
                          ? h(
                              "div",
                              { class: "kfl-mono kfl-muted" },
                              tr("creds.aliasList", { aliases: cred.aliases.join(", ") }),
                            )
                          : null,
                      ]),
                      h("div", { class: "kfl-cred-controls" }, [
                        h("label", { class: "kfl-checkbox-label" }, [
                          h("input", {
                            type: "checkbox",
                            checked: Boolean(cred.enabled_local),
                            disabled: store.state.busy,
                            "data-testid": `kfl-cred-toggle-local-${cred.env_name}`,
                            onChange: () =>
                              void handleToggleCredential(cred.env_name, {
                                enabled_local: !cred.enabled_local,
                              }),
                          }),
                          h("span", null, tr("creds.enableLocal", {})),
                        ]),
                        h("label", { class: "kfl-checkbox-label" }, [
                          h("input", {
                            type: "checkbox",
                            checked: Boolean(cred.forward_to_ssh),
                            disabled: store.state.busy,
                            "data-testid": `kfl-cred-toggle-forward-${cred.env_name}`,
                            onChange: () =>
                              void handleToggleCredential(cred.env_name, {
                                forward_to_ssh: !cred.forward_to_ssh,
                              }),
                          }),
                          h("span", null, tr("creds.forwardSsh", {})),
                        ]),
                        h(
                          "button",
                          {
                            type: "button",
                            class: "kfl-btn kfl-btn--xs",
                            "data-testid": `kfl-cred-update-${cred.env_name}`,
                            onClick: () => loadCredForEdit(cred),
                          },
                          tr("creds.updateBtn", {}),
                        ),
                        h(
                          "button",
                          {
                            type: "button",
                            class: "kfl-btn kfl-btn--xs kfl-btn--danger",
                            disabled: store.state.busy,
                            "data-testid": `kfl-cred-delete-${cred.env_name}`,
                            onClick: () => void handleDeleteCredential(cred.env_name),
                          },
                          tr("creds.deleteBtn", {}),
                        ),
                      ]),
                    ]),
                  ),
                ),
        ])
      }

      function renderPreviewTab() {
        return h("div", { class: "kfl-pane", "data-testid": "kfl-pane-preview" }, [
          h("div", { class: "kfl-preview-card" }, [
            h("h3", { class: "kfl-section-title" }, tr("preview.title", {})),
            h("p", { class: "kfl-muted" }, tr("preview.desc", {})),
            h("div", { class: "kfl-preview-controls" }, [
              h("label", { class: "kfl-checkbox-label" }, [
                h("input", {
                  type: "checkbox",
                  checked: Boolean(store.state.pin_prompt_per_session),
                  disabled: store.state.busy,
                  "data-testid": "kfl-preview-pin-toggle",
                  onChange: () => void handlePinToggle(),
                }),
                h("span", null, tr("preview.pinLabel", {})),
              ]),
              h(
                "button",
                {
                  type: "button",
                  class: "kfl-btn kfl-btn--sm kfl-btn--primary",
                  disabled: store.state.busy,
                  "data-testid": "kfl-preview-refresh-btn",
                  onClick: () => void handleRefreshPrompt(),
                },
                tr("preview.refreshBtn", {}),
              ),
            ]),
            h("p", { class: "kfl-muted" }, tr("preview.pinHint", {})),
            h(
              "pre",
              { class: "kfl-prompt-box", "data-testid": "kfl-prompt-preview" },
              store.state.overview.prompt_preview || tr("preview.empty", {}),
            ),
          ]),
        ])
      }

      return () =>
        h("div", { class: "kfl-studio", "data-testid": "kfl-studio-root" }, [
          h("header", { class: "kfl-topbar" }, [
            h("div", { class: "kfl-topbar-left" }, [
              h("h2", { class: "kfl-studio-title" }, tr("studio.title", {})),
              h(
                "span",
                { class: "kfl-badge kfl-badge--info", "data-testid": "kfl-storage-badge" },
                store.state.storage_backend === "keychain"
                  ? tr("studio.backendKeychain", {})
                  : tr("studio.backendFile", {}),
              ),
              h(
                "span",
                { class: "kfl-badge kfl-badge--ok" },
                tr("studio.statNodes", {
                  active: store.state.overview.active_node_count,
                  total: store.state.overview.total_node_count,
                }),
              ),
              h(
                "span",
                { class: "kfl-badge kfl-badge--ok" },
                tr("studio.statCreds", { count: store.state.overview.active_cred_count }),
              ),
            ]),
            h("div", { class: "kfl-topbar-right" }, [
              h(
                "button",
                {
                  type: "button",
                  class: "kfl-btn kfl-btn--sm kfl-btn--primary",
                  "data-testid": "kfl-btn-add-node",
                  onClick: () => {
                    editingNode.value = null
                    nodeModalOpen.value = true
                  },
                },
                [iconPlus(), h("span", null, tr("studio.btnAddNode", {}))],
              ),
              h(
                "button",
                {
                  type: "button",
                  class: "kfl-btn kfl-btn--sm",
                  "data-testid": "kfl-btn-import-ssh",
                  onClick: () => {
                    importModalOpen.value = true
                  },
                },
                tr("studio.btnImportSsh", {}),
              ),
              h(
                "button",
                {
                  type: "button",
                  class: "kfl-btn kfl-btn--sm",
                  "data-testid": "kfl-btn-add-cred",
                  onClick: () => {
                    activeTab.value = "credentials"
                    applyPreset(CREDENTIAL_PRESETS[0])
                  },
                },
                [iconPlus(), h("span", null, tr("studio.btnAddCred", {}))],
              ),
            ]),
          ]),

          renderOwnerLoadingBanner("kfl-owner-loading"),
          renderOwnerErrorBanner("kfl-owner-error", "kfl-owner-refresh-btn"),

          store.state.error
            ? h("div", { class: "kfl-error-banner", role: "alert" }, store.state.error)
            : null,

          h("nav", { class: "kfl-tabs", role: "tablist" }, [
            h(
              "button",
              {
                type: "button",
                role: "tab",
                "aria-selected": String(activeTab.value === "nodes"),
                class: ["kfl-tab", activeTab.value === "nodes" ? "kfl-tab--active" : ""],
                "data-testid": "kfl-tab-nodes",
                onClick: () => {
                  activeTab.value = "nodes"
                },
              },
              tr("tab.nodes", {}),
            ),
            h(
              "button",
              {
                type: "button",
                role: "tab",
                "aria-selected": String(activeTab.value === "colab"),
                class: ["kfl-tab", activeTab.value === "colab" ? "kfl-tab--active" : ""],
                "data-testid": "kfl-tab-colab",
                onClick: () => {
                  activeTab.value = "colab"
                },
              },
              tr("tab.colab", {}),
            ),
            h(
              "button",
              {
                type: "button",
                role: "tab",
                "aria-selected": String(activeTab.value === "credentials"),
                class: ["kfl-tab", activeTab.value === "credentials" ? "kfl-tab--active" : ""],
                "data-testid": "kfl-tab-credentials",
                onClick: () => {
                  activeTab.value = "credentials"
                },
              },
              tr("tab.credentials", {}),
            ),
            h(
              "button",
              {
                type: "button",
                role: "tab",
                "aria-selected": String(activeTab.value === "preview"),
                class: ["kfl-tab", activeTab.value === "preview" ? "kfl-tab--active" : ""],
                "data-testid": "kfl-tab-preview",
                onClick: () => {
                  activeTab.value = "preview"
                },
              },
              tr("tab.preview", {}),
            ),
          ]),

          h("div", { class: "kfl-tab-body" }, [
            activeTab.value === "nodes"
              ? renderNodesTab()
              : activeTab.value === "colab"
                ? renderColabTab()
                : activeTab.value === "credentials"
                  ? renderCredentialsTab()
                  : renderPreviewTab(),
          ]),

          h(NodeEditorModal, {
            open: nodeModalOpen.value,
            editingNode: editingNode.value,
            store,
            tr,
            onClose: () => {
              nodeModalOpen.value = false
              editingNode.value = null
            },
          }),
          h(QuickSwapModal, {
            node: swapTarget.value,
            store,
            tr,
            onClose: () => {
              swapTarget.value = null
            },
          }),
          h(BootstrapNodeModal, {
            node: bootstrapTarget.value,
            store,
            tr,
            onClose: () => {
              bootstrapTarget.value = null
            },
          }),
          h(ImportSshConfigModal, {
            open: importModalOpen.value,
            store,
            tr,
            onClose: () => {
              importModalOpen.value = false
            },
          }),
        ])
    },
  })
}
