/**
 * Focused modal dialogs for kohaku-fleet Studio:
 * - NodeEditorModal (with Paste SSH Command auto-parse via POST /parse-ssh)
 * - QuickSwapModal (update an existing alias to a new SSH target)
 * - BootstrapNodeModal (one-shot passwordless SSH key setup + optional 0600 env sync)
 * - ImportSshConfigModal (dry-run scan + selective import from ~/.ssh/config)
 */

import { Teleport, defineComponent, h, ref, watch } from "vue"
import { notify } from "@kohakuterrarium/ui-sdk"

import { extractApiError } from "./utils.js"

export const NodeEditorModal = defineComponent({
  name: "KohakuFleetNodeEditorModal",
  props: {
    open: { type: Boolean, required: true },
    editingNode: { type: Object, default: null },
    store: { type: Object, required: true },
    tr: { type: Function, required: true },
  },
  emits: ["close"],
  setup(props, { emit }) {
    const rawSshCmd = ref("")
    const alias = ref("")
    const host = ref("")
    const port = ref(22)
    const user = ref("root")
    const identityFile = ref("")
    const proxyJump = ref("")
    const workdir = ref("")
    const gpuLabel = ref("")
    const note = ref("")
    const sshPassword = ref("")
    const clearSshPassword = ref(false)
    const active = ref(true)
    const isPrimary = ref(false)
    const parsing = ref(false)
    const saving = ref(false)
    const errorText = ref("")

    watch(
      [() => props.open, () => props.editingNode],
      ([isOpen, node]) => {
        if (!isOpen) return
        errorText.value = ""
        rawSshCmd.value = ""
        sshPassword.value = ""
        clearSshPassword.value = false
        if (node && typeof node === "object") {
          alias.value = node.alias || ""
          host.value = node.host || ""
          port.value = Number(node.port) || 22
          user.value = node.user || "root"
          identityFile.value = node.identity_file || ""
          proxyJump.value = node.proxy_jump || ""
          workdir.value = node.workdir || ""
          gpuLabel.value = node.gpu_label || ""
          note.value = node.note || ""
          active.value = Boolean(node.active)
          isPrimary.value = Boolean(node.is_primary)
        } else {
          alias.value = ""
          host.value = ""
          port.value = 22
          user.value = "root"
          identityFile.value = ""
          proxyJump.value = ""
          workdir.value = ""
          gpuLabel.value = ""
          note.value = ""
          active.value = true
          isPrimary.value = false
        }
      },
      { immediate: true },
    )

    async function handleParseSsh() {
      const raw = rawSshCmd.value.trim()
      if (!raw) return
      parsing.value = true
      errorText.value = ""
      try {
        const parsed = await props.store.parseSsh(raw)
        if (parsed && typeof parsed === "object") {
          if (parsed.host) host.value = parsed.host
          if (parsed.port) port.value = Number(parsed.port) || 22
          if (parsed.user) user.value = parsed.user
          if (parsed.identity_file) identityFile.value = parsed.identity_file
        }
      } catch (err) {
        errorText.value = extractApiError(err, "SSH parse failed")
      } finally {
        parsing.value = false
      }
    }

    async function handleSubmit() {
      errorText.value = ""
      const cleanAlias = alias.value.trim()
      const cleanHost = host.value.trim()
      if (!cleanAlias) {
        errorText.value = "Alias is required."
        return
      }
      if (!cleanHost && !rawSshCmd.value.trim()) {
        errorText.value = "Host or SSH command is required."
        return
      }
      saving.value = true
      const enteredPassword = sshPassword.value
      sshPassword.value = ""
      try {
        await props.store.upsertNode({
          alias: cleanAlias,
          host: cleanHost,
          port: Number(port.value) || 22,
          user: user.value.trim() || "root",
          identity_file: identityFile.value.trim(),
          proxy_jump: proxyJump.value.trim(),
          workdir: workdir.value.trim(),
          gpu_label: gpuLabel.value.trim(),
          note: note.value.trim(),
          active: Boolean(active.value),
          is_primary: Boolean(isPrimary.value),
          ...(rawSshCmd.value.trim() ? { raw_ssh_cmd: rawSshCmd.value.trim() } : {}),
          ...(clearSshPassword.value
            ? { clear_ssh_password: true }
            : enteredPassword
              ? { ssh_password: enteredPassword }
              : {}),
        })
        notify(props.tr("toast.saved", {}), "success")
        emit("close")
      } catch (err) {
        errorText.value = extractApiError(err, "Save host failed")
      } finally {
        saving.value = false
      }
    }

    return () => {
      if (!props.open) return null
      const isEdit = Boolean(props.editingNode && props.editingNode.alias)
      return h(Teleport, { to: "body" }, [
        h(
          "div",
          {
            class: "kfl-modal-backdrop",
            onClick: () => {
              if (!saving.value) emit("close")
            },
          },
          [
            h(
              "section",
              {
                class: "kfl-modal",
                role: "dialog",
                "aria-modal": "true",
                "data-testid": "kfl-node-modal",
                onClick: (ev) => ev.stopPropagation(),
              },
              [
                h("header", { class: "kfl-modal-head" }, [
                  h(
                    "h3",
                    { class: "kfl-modal-title" },
                    isEdit
                      ? props.tr("modal.nodeEditTitle", { alias: props.editingNode.alias })
                      : props.tr("modal.nodeAddTitle", {}),
                  ),
                  h(
                    "button",
                    {
                      type: "button",
                      class: "kfl-btn kfl-btn--xs",
                      onClick: () => emit("close"),
                    },
                    props.tr("modal.close", {}),
                  ),
                ]),
                h("div", { class: "kfl-modal-body" }, [
                  errorText.value
                    ? h("div", { class: "kfl-error-banner", role: "alert" }, errorText.value)
                    : null,
                  h("div", { class: "kfl-parse-box" }, [
                    h("label", { class: "kfl-label" }, props.tr("modal.parseSshLabel", {})),
                    h("div", { class: "kfl-inline-row" }, [
                      h("input", {
                        type: "text",
                        class: "kfl-input",
                        value: rawSshCmd.value,
                        placeholder: props.tr("modal.parseSshPlaceholder", {}),
                        "data-testid": "kfl-node-raw-ssh",
                        onInput: (ev) => {
                          rawSshCmd.value = ev.target.value
                        },
                        onBlur: () => {
                          if (rawSshCmd.value.trim()) void handleParseSsh()
                        },
                      }),
                      h(
                        "button",
                        {
                          type: "button",
                          class: "kfl-btn kfl-btn--sm kfl-btn--primary",
                          disabled: parsing.value || !rawSshCmd.value.trim(),
                          "data-testid": "kfl-node-parse-btn",
                          onClick: () => void handleParseSsh(),
                        },
                        props.tr("modal.parseSshBtn", {}),
                      ),
                    ]),
                  ]),
                  h("div", { class: "kfl-form-grid" }, [
                    h("label", { class: "kfl-field" }, [
                      h("span", { class: "kfl-label" }, props.tr("modal.alias", {})),
                      h("input", {
                        type: "text",
                        class: "kfl-input",
                        value: alias.value,
                        disabled: isEdit,
                        placeholder: props.tr("modal.aliasPlaceholder", {}),
                        "data-testid": "kfl-node-alias",
                        onInput: (ev) => {
                          alias.value = ev.target.value
                        },
                      }),
                    ]),
                    h("label", { class: "kfl-field" }, [
                      h("span", { class: "kfl-label" }, props.tr("modal.gpuLabel", {})),
                      h("input", {
                        type: "text",
                        class: "kfl-input",
                        value: gpuLabel.value,
                        placeholder: props.tr("modal.gpuLabelPlaceholder", {}),
                        "data-testid": "kfl-node-gpu-label",
                        onInput: (ev) => {
                          gpuLabel.value = ev.target.value
                        },
                      }),
                    ]),
                    h("label", { class: "kfl-field" }, [
                      h("span", { class: "kfl-label" }, props.tr("modal.host", {})),
                      h("input", {
                        type: "text",
                        class: "kfl-input",
                        value: host.value,
                        "data-testid": "kfl-node-host",
                        onInput: (ev) => {
                          host.value = ev.target.value
                        },
                      }),
                    ]),
                    h("label", { class: "kfl-field" }, [
                      h("span", { class: "kfl-label" }, props.tr("modal.port", {})),
                      h("input", {
                        type: "number",
                        min: "1",
                        max: "65535",
                        class: "kfl-input",
                        value: port.value,
                        "data-testid": "kfl-node-port",
                        onInput: (ev) => {
                          port.value = Number(ev.target.value) || 22
                        },
                      }),
                    ]),
                    h("label", { class: "kfl-field" }, [
                      h("span", { class: "kfl-label" }, props.tr("modal.user", {})),
                      h("input", {
                        type: "text",
                        class: "kfl-input",
                        value: user.value,
                        "data-testid": "kfl-node-user",
                        onInput: (ev) => {
                          user.value = ev.target.value
                        },
                      }),
                    ]),
                    h("label", { class: "kfl-field" }, [
                      h("span", { class: "kfl-label" }, props.tr("modal.workdir", {})),
                      h("input", {
                        type: "text",
                        class: "kfl-input",
                        value: workdir.value,
                        placeholder: props.tr("modal.workdirPlaceholder", {}),
                        "data-testid": "kfl-node-workdir",
                        onInput: (ev) => {
                          workdir.value = ev.target.value
                        },
                      }),
                    ]),
                    h("label", { class: "kfl-field" }, [
                      h("span", { class: "kfl-label" }, props.tr("modal.identityFile", {})),
                      h("input", {
                        type: "text",
                        class: "kfl-input",
                        value: identityFile.value,
                        "data-testid": "kfl-node-identity",
                        onInput: (ev) => {
                          identityFile.value = ev.target.value
                        },
                      }),
                    ]),
                    h("label", { class: "kfl-field" }, [
                      h("span", { class: "kfl-label" }, props.tr("modal.proxyJump", {})),
                      h("input", {
                        type: "text",
                        class: "kfl-input",
                        value: proxyJump.value,
                        "data-testid": "kfl-node-proxy",
                        onInput: (ev) => {
                          proxyJump.value = ev.target.value
                        },
                      }),
                    ]),
                  ]),
                  h("label", { class: "kfl-field" }, [
                    h("span", { class: "kfl-label" }, props.tr("modal.note", {})),
                    h("input", {
                      type: "text",
                      class: "kfl-input",
                      value: note.value,
                      "data-testid": "kfl-node-note",
                      onInput: (ev) => {
                        note.value = ev.target.value
                      },
                    }),
                  ]),
                  h("div", { class: "kfl-field" }, [
                    h("label", { class: "kfl-label" }, props.tr("modal.sshPassword", {})),
                    h("input", {
                      type: "password",
                      autocomplete: "new-password",
                      class: "kfl-input",
                      value: sshPassword.value,
                      disabled: clearSshPassword.value,
                      placeholder: props.tr("modal.sshPasswordPlaceholder", {}),
                      "data-testid": "kfl-node-ssh-password",
                      onInput: (ev) => {
                        sshPassword.value = ev.target.value
                      },
                    }),
                    h("span", { class: "kfl-muted" }, props.tr("modal.sshPasswordHint", {})),
                    isEdit && props.editingNode && props.editingNode.has_saved_password
                      ? h("div", { class: "kfl-password-saved-row" }, [
                          h("span", { class: "kfl-badge kfl-badge--vault" }, props.tr("modal.sshPasswordSavedHint", {})),
                          h("label", { class: "kfl-checkbox-label" }, [
                            h("input", {
                              type: "checkbox",
                              checked: clearSshPassword.value,
                              "data-testid": "kfl-node-clear-password",
                              onChange: (ev) => {
                                clearSshPassword.value = Boolean(ev.target.checked)
                                if (clearSshPassword.value) sshPassword.value = ""
                              },
                            }),
                            h("span", null, props.tr("modal.clearSavedPassword", {})),
                          ]),
                        ])
                      : null,
                  ]),
                  h("div", { class: "kfl-check-stack" }, [
                    h("label", { class: "kfl-checkbox-label" }, [
                      h("input", {
                        type: "checkbox",
                        checked: active.value,
                        "data-testid": "kfl-node-active",
                        onChange: (ev) => {
                          active.value = Boolean(ev.target.checked)
                        },
                      }),
                      h("span", null, props.tr("modal.activeNow", {})),
                    ]),
                    h("label", { class: "kfl-checkbox-label" }, [
                      h("input", {
                        type: "checkbox",
                        checked: isPrimary.value,
                        "data-testid": "kfl-node-primary",
                        onChange: (ev) => {
                          isPrimary.value = Boolean(ev.target.checked)
                        },
                      }),
                      h("span", null, props.tr("modal.setPrimary", {})),
                    ]),
                  ]),
                ]),
                h("footer", { class: "kfl-modal-foot" }, [
                  h(
                    "button",
                    {
                      type: "button",
                      class: "kfl-btn kfl-btn--sm",
                      disabled: saving.value,
                      onClick: () => emit("close"),
                    },
                    props.tr("modal.cancel", {}),
                  ),
                  h(
                    "button",
                    {
                      type: "button",
                      class: "kfl-btn kfl-btn--sm kfl-btn--primary",
                      disabled: saving.value,
                      "data-testid": "kfl-node-save-btn",
                      onClick: () => void handleSubmit(),
                    },
                    props.tr("modal.save", {}),
                  ),
                ]),
              ],
            ),
          ],
        ),
      ])
    }
  },
})

export const QuickSwapModal = defineComponent({
  name: "KohakuFleetQuickSwapModal",
  props: {
    node: { type: Object, default: null },
    store: { type: Object, required: true },
    tr: { type: Function, required: true },
  },
  emits: ["close"],
  setup(props, { emit }) {
    const rawSsh = ref("")
    const workdir = ref("")
    const note = ref("")
    const busy = ref(false)
    const errorText = ref("")

    watch(
      () => props.node,
      (n) => {
        if (!n) return
        rawSsh.value = ""
        workdir.value = n.workdir || ""
        note.value = n.note || ""
        errorText.value = ""
      },
      { immediate: true },
    )

    async function handleSwap() {
      if (!props.node || !rawSsh.value.trim()) return
      busy.value = true
      errorText.value = ""
      try {
        await props.store.quickSwapNode({
          alias: props.node.alias,
          raw_ssh_cmd: rawSsh.value.trim(),
          workdir: workdir.value.trim(),
          note: note.value.trim(),
        })
        notify(props.tr("toast.swapped", { alias: props.node.alias }), "success")
        emit("close")
      } catch (err) {
        errorText.value = extractApiError(err, "Quick swap failed")
      } finally {
        busy.value = false
      }
    }

    return () => {
      if (!props.node) return null
      return h(Teleport, { to: "body" }, [
        h(
          "div",
          {
            class: "kfl-modal-backdrop",
            onClick: () => {
              if (!busy.value) emit("close")
            },
          },
          [
            h(
              "section",
              {
                class: "kfl-modal kfl-modal--narrow",
                role: "dialog",
                "aria-modal": "true",
                "data-testid": "kfl-swap-modal",
                onClick: (ev) => ev.stopPropagation(),
              },
              [
                h("header", { class: "kfl-modal-head" }, [
                  h("h3", { class: "kfl-modal-title" }, props.tr("modal.swapTitle", { alias: props.node.alias })),
                  h("button", { type: "button", class: "kfl-btn kfl-btn--xs", onClick: () => emit("close") }, props.tr("modal.close", {})),
                ]),
                h("div", { class: "kfl-modal-body" }, [
                  h("p", { class: "kfl-muted" }, props.tr("modal.swapDesc", { alias: props.node.alias })),
                  errorText.value ? h("div", { class: "kfl-error-banner" }, errorText.value) : null,
                  h("label", { class: "kfl-field" }, [
                    h("span", { class: "kfl-label" }, props.tr("modal.parseSshLabel", {})),
                    h("input", {
                      type: "text",
                      class: "kfl-input",
                      value: rawSsh.value,
                      placeholder: props.tr("modal.parseSshPlaceholder", {}),
                      "data-testid": "kfl-swap-raw-ssh",
                      onInput: (ev) => {
                        rawSsh.value = ev.target.value
                      },
                    }),
                  ]),
                  h("label", { class: "kfl-field" }, [
                    h("span", { class: "kfl-label" }, props.tr("modal.workdir", {})),
                    h("input", {
                      type: "text",
                      class: "kfl-input",
                      value: workdir.value,
                      "data-testid": "kfl-swap-workdir",
                      onInput: (ev) => {
                        workdir.value = ev.target.value
                      },
                    }),
                  ]),
                  h("label", { class: "kfl-field" }, [
                    h("span", { class: "kfl-label" }, props.tr("modal.note", {})),
                    h("input", {
                      type: "text",
                      class: "kfl-input",
                      value: note.value,
                      "data-testid": "kfl-swap-note",
                      onInput: (ev) => {
                        note.value = ev.target.value
                      },
                    }),
                  ]),
                ]),
                h("footer", { class: "kfl-modal-foot" }, [
                  h("button", { type: "button", class: "kfl-btn kfl-btn--sm", disabled: busy.value, onClick: () => emit("close") }, props.tr("modal.cancel", {})),
                  h(
                    "button",
                    {
                      type: "button",
                      class: "kfl-btn kfl-btn--sm kfl-btn--primary",
                      disabled: busy.value || !rawSsh.value.trim(),
                      "data-testid": "kfl-swap-submit",
                      onClick: () => void handleSwap(),
                    },
                    props.tr("modal.swapBtn", {}),
                  ),
                ]),
              ],
            ),
          ],
        ),
      ])
    }
  },
})

export const BootstrapNodeModal = defineComponent({
  name: "KohakuFleetBootstrapModal",
  props: {
    node: { type: Object, default: null },
    store: { type: Object, required: true },
    tr: { type: Function, required: true },
  },
  emits: ["close"],
  setup(props, { emit }) {
    const password = ref("")
    const pubkeyPath = ref("")
    const syncEnvFile = ref(false)
    const busy = ref(false)
    const resultInfo = ref(null)

    watch(
      () => props.node,
      () => {
        password.value = ""
        pubkeyPath.value = ""
        syncEnvFile.value = false
        resultInfo.value = null
      },
      { immediate: true },
    )

    async function handleBootstrap() {
      if (!props.node) return
      busy.value = true
      resultInfo.value = null
      const oneShotPwd = password.value
      password.value = ""
      try {
        const res = await props.store.bootstrapNode({
          alias: props.node.alias,
          ...(oneShotPwd ? { password: oneShotPwd } : {}),
          ...(pubkeyPath.value ? { pubkey_path: pubkeyPath.value } : {}),
          sync_env_file: Boolean(syncEnvFile.value),
        })
        if (res && res.ok) {
          if (res.auth_mode === "password_vault") {
            const msg = props.tr("modal.bootstrapGatewayVaultOk", {})
            resultInfo.value = {
              ok: true,
              detail: res.gpu_summary ? `${msg} (${res.gpu_summary})` : msg,
            }
            notify(msg, "success")
          } else {
            const msg = props.tr("toast.bootstrapped", { alias: props.node.alias })
            resultInfo.value = {
              ok: true,
              detail: res.detail || msg,
            }
            notify(msg, "success")
          }
        } else {
          const detail =
            (res && res.detail) ||
            props.tr("modal.bootstrapUnverified", { detail: "unverified" })
          resultInfo.value = { ok: false, detail }
          notify(detail, "warning")
        }
      } catch (err) {
        resultInfo.value = { ok: false, detail: extractApiError(err, "Bootstrap failed") }
      } finally {
        busy.value = false
      }
    }

    return () => {
      if (!props.node) return null
      return h(Teleport, { to: "body" }, [
        h(
          "div",
          {
            class: "kfl-modal-backdrop",
            onClick: () => {
              if (!busy.value) emit("close")
            },
          },
          [
            h(
              "section",
              {
                class: "kfl-modal kfl-modal--narrow",
                role: "dialog",
                "aria-modal": "true",
                "data-testid": "kfl-bootstrap-modal",
                onClick: (ev) => ev.stopPropagation(),
              },
              [
                h("header", { class: "kfl-modal-head" }, [
                  h("h3", { class: "kfl-modal-title" }, props.tr("modal.bootstrapTitle", { alias: props.node.alias })),
                  h("button", { type: "button", class: "kfl-btn kfl-btn--xs", onClick: () => emit("close") }, props.tr("modal.close", {})),
                ]),
                h("div", { class: "kfl-modal-body" }, [
                  h("p", { class: "kfl-muted" }, props.tr("modal.bootstrapDesc", {})),
                  resultInfo.value
                    ? h(
                        "div",
                        {
                          class: [
                            "kfl-result-banner",
                            resultInfo.value.ok ? "kfl-result-banner--ok" : "kfl-result-banner--err",
                          ],
                          "data-testid": "kfl-bootstrap-result",
                        },
                        resultInfo.value.detail || (resultInfo.value.ok ? "OK" : "Failed"),
                      )
                    : null,
                  h("label", { class: "kfl-field" }, [
                    h("span", { class: "kfl-label" }, props.tr("modal.bootstrapPwd", {})),
                    h("input", {
                      type: "password",
                      autocomplete: "off",
                      class: "kfl-input",
                      value: password.value,
                      "data-testid": "kfl-bootstrap-password",
                      onInput: (ev) => {
                        password.value = ev.target.value
                      },
                    }),
                  ]),
                  h("label", { class: "kfl-field" }, [
                    h("span", { class: "kfl-label" }, props.tr("modal.bootstrapPubkey", {})),
                    h(
                      "select",
                      {
                        class: "kfl-select",
                        value: pubkeyPath.value,
                        "data-testid": "kfl-bootstrap-pubkey",
                        onChange: (ev) => {
                          pubkeyPath.value = ev.target.value
                        },
                      },
                      [
                        h("option", { value: "" }, props.tr("modal.bootstrapAutoKey", {})),
                        ...props.store.state.ssh_pubkeys.map((k) =>
                          h("option", { key: k.path, value: k.path }, `${k.name} (${k.path})`),
                        ),
                      ],
                    ),
                  ]),
                  h("label", { class: "kfl-checkbox-label" }, [
                    h("input", {
                      type: "checkbox",
                      checked: syncEnvFile.value,
                      "data-testid": "kfl-bootstrap-sync-env",
                      onChange: (ev) => {
                        syncEnvFile.value = Boolean(ev.target.checked)
                      },
                    }),
                    h("span", null, props.tr("modal.bootstrapSyncEnv", {})),
                  ]),
                ]),
                h("footer", { class: "kfl-modal-foot" }, [
                  h("button", { type: "button", class: "kfl-btn kfl-btn--sm", disabled: busy.value, onClick: () => emit("close") }, props.tr("modal.close", {})),
                  h(
                    "button",
                    {
                      type: "button",
                      class: "kfl-btn kfl-btn--sm kfl-btn--primary",
                      disabled: busy.value,
                      "data-testid": "kfl-bootstrap-submit",
                      onClick: () => void handleBootstrap(),
                    },
                    busy.value ? props.tr("modal.bootstrapRunning", {}) : props.tr("modal.bootstrapBtn", {}),
                  ),
                ]),
              ],
            ),
          ],
        ),
      ])
    }
  },
})

export const ImportSshConfigModal = defineComponent({
  name: "KohakuFleetImportSshModal",
  props: {
    open: { type: Boolean, required: true },
    store: { type: Object, required: true },
    tr: { type: Function, required: true },
  },
  emits: ["close"],
  setup(props, { emit }) {
    const candidates = ref([])
    const selected = ref([])
    const loading = ref(false)
    const importing = ref(false)
    const errorText = ref("")

    async function loadCandidates() {
      loading.value = true
      errorText.value = ""
      try {
        const res = await props.store.importSshConfig(true, null)
        const list = res && Array.isArray(res.candidates) ? res.candidates : []
        candidates.value = list
        selected.value = list.map((c) => c.alias).filter(Boolean)
      } catch (err) {
        errorText.value = extractApiError(err, "Failed to scan ~/.ssh/config")
      } finally {
        loading.value = false
      }
    }

    watch(
      () => props.open,
      (isOpen) => {
        if (isOpen) void loadCandidates()
      },
      { immediate: true },
    )

    function toggleCandidate(alias) {
      const cur = selected.value.slice()
      const idx = cur.indexOf(alias)
      if (idx >= 0) cur.splice(idx, 1)
      else cur.push(alias)
      selected.value = cur
    }

    async function handleImport() {
      if (selected.value.length === 0) return
      importing.value = true
      errorText.value = ""
      try {
        const res = await props.store.importSshConfig(false, selected.value)
        const count = res && Array.isArray(res.imported) ? res.imported.length : selected.value.length
        notify(props.tr("toast.imported", { count }), "success")
        emit("close")
      } catch (err) {
        errorText.value = extractApiError(err, "Import failed")
      } finally {
        importing.value = false
      }
    }

    return () => {
      if (!props.open) return null
      return h(Teleport, { to: "body" }, [
        h(
          "div",
          {
            class: "kfl-modal-backdrop",
            onClick: () => {
              if (!importing.value) emit("close")
            },
          },
          [
            h(
              "section",
              {
                class: "kfl-modal kfl-modal--narrow",
                role: "dialog",
                "aria-modal": "true",
                "data-testid": "kfl-import-modal",
                onClick: (ev) => ev.stopPropagation(),
              },
              [
                h("header", { class: "kfl-modal-head" }, [
                  h("h3", { class: "kfl-modal-title" }, props.tr("modal.importTitle", {})),
                  h("button", { type: "button", class: "kfl-btn kfl-btn--xs", onClick: () => emit("close") }, props.tr("modal.close", {})),
                ]),
                h("div", { class: "kfl-modal-body" }, [
                  h("p", { class: "kfl-muted" }, props.tr("modal.importDesc", {})),
                  errorText.value ? h("div", { class: "kfl-error-banner" }, errorText.value) : null,
                  loading.value
                    ? h("div", { class: "kfl-empty-panel" }, "...")
                    : candidates.value.length === 0
                      ? h("div", { class: "kfl-empty-panel" }, props.tr("modal.importEmpty", {}))
                      : h(
                          "ul",
                          { class: "kfl-import-list" },
                          candidates.value.map((c) => {
                            const checked = selected.value.includes(c.alias)
                            return h(
                              "li",
                              { key: c.alias, class: "kfl-import-item" },
                              [
                                h("label", { class: "kfl-checkbox-label" }, [
                                  h("input", {
                                    type: "checkbox",
                                    checked,
                                    "data-testid": `kfl-import-check-${c.alias}`,
                                    onChange: () => toggleCandidate(c.alias),
                                  }),
                                  h("strong", null, c.alias),
                                ]),
                                h("span", { class: "kfl-mono kfl-muted" }, `${c.user || "root"}@${c.host}:${c.port || 22}`),
                              ],
                            )
                          }),
                        ),
                ]),
                h("footer", { class: "kfl-modal-foot" }, [
                  h("button", { type: "button", class: "kfl-btn kfl-btn--sm", disabled: importing.value, onClick: () => emit("close") }, props.tr("modal.cancel", {})),
                  h(
                    "button",
                    {
                      type: "button",
                      class: "kfl-btn kfl-btn--sm kfl-btn--primary",
                      disabled: importing.value || selected.value.length === 0,
                      "data-testid": "kfl-import-submit",
                      onClick: () => void handleImport(),
                    },
                    props.tr("modal.importBtn", { count: selected.value.length }),
                  ),
                ]),
              ],
            ),
          ],
        ),
      ])
    }
  },
})
