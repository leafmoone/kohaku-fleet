/**
 * Settings section ("fleet-settings") for kohaku-fleet.
 * Provides quick ecosystem token setup (HF_TOKEN / MODELSCOPE_API_TOKEN / SWANLAB_API_KEY),
 * encrypted backend status, KV cache pinning switch, and a direct jump to Fleet Studio.
 */

import { defineComponent, h, onBeforeUnmount, ref } from "vue"
import {
  ActionButton,
  SettingsGroup,
  SettingsRow,
  notify,
  useLocale,
  useOwner,
} from "@kohakuterrarium/ui-sdk"

import { translateFleetText } from "./i18n.js"
import { CREDENTIAL_PRESETS, extractApiError, isValidEnvName } from "./utils.js"

export function createSettingsView(store) {
  return defineComponent({
    name: "KohakuFleetSettingsView",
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

      const presetId = ref("hf")
      const envName = ref("HF_TOKEN")
      const label = ref("Hugging Face")
      const aliases = ref(["HUGGING_FACE_HUB_TOKEN"])
      const secretVal = ref("")
      const enableLocal = ref(true)
      const forwardSsh = ref(true)
      const busy = ref(false)

      onBeforeUnmount(() => {
        unregisterOwner()
      })

      function onPresetChange(nextId) {
        presetId.value = nextId
        const found = CREDENTIAL_PRESETS.find((p) => p.id === nextId)
        if (found) {
          envName.value = found.env_name
          label.value = found.label
          aliases.value = Array.from(found.aliases)
          enableLocal.value = found.enabled_local
          forwardSsh.value = found.forward_to_ssh
        }
      }

      async function handleQuickSaveCred() {
        const cleanEnv = envName.value.trim()
        if (!isValidEnvName(cleanEnv)) {
          notify(tr("creds.errEnvName", {}), "warning")
          return
        }
        const secret = secretVal.value.trim()
        secretVal.value = ""
        busy.value = true
        try {
          await store.upsertCredential({
            env_name: cleanEnv,
            label: label.value.trim() || cleanEnv,
            aliases: aliases.value,
            enabled_local: Boolean(enableLocal.value),
            forward_to_ssh: Boolean(forwardSsh.value),
            ...(secret ? { secret_value: secret } : {}),
          })
          notify(tr("toast.saved", {}), "success")
        } catch (err) {
          notify(extractApiError(err, "Save failed"), "error")
        } finally {
          busy.value = false
        }
      }

      async function handleTogglePin() {
        busy.value = true
        try {
          await store.savePreferences(!store.state.pin_prompt_per_session)
          notify(tr("toast.saved", {}), "success")
        } catch (err) {
          notify(extractApiError(err, "Update preference failed"), "error")
        } finally {
          busy.value = false
        }
      }

      async function handleRefreshPrompt() {
        busy.value = true
        try {
          await store.refreshPromptCache()
          notify(tr("toast.promptRefreshed", {}), "success")
        } catch (err) {
          notify(extractApiError(err, "Refresh failed"), "error")
        } finally {
          busy.value = false
        }
      }

      return () =>
        h("div", { class: "kfl-settings", "data-testid": "kfl-settings-root" }, [
          store.state.ownerStatus === "loading"
            ? h(
                "div",
                {
                  class: "kfl-info-banner",
                  role: "status",
                  "data-testid": "kfl-settings-owner-loading",
                },
                tr("owner.loadingHint", {}),
              )
            : null,
          store.state.ownerError || store.state.ownerStatus === "error"
            ? h(
                "div",
                {
                  class: "kfl-error-banner kfl-error-banner--row",
                  role: "alert",
                  "data-testid": "kfl-settings-owner-error",
                },
                [
                  h(
                    "span",
                    null,
                    tr("owner.loadErrorTitle", {
                      detail: store.state.ownerError || tr("owner.loadErrorFallback", {}),
                    }),
                  ),
                  h(
                    "button",
                    {
                      type: "button",
                      class: "kfl-btn kfl-btn--xs",
                      disabled: store.state.ownerStatus === "loading",
                      "data-testid": "kfl-settings-owner-refresh-btn",
                      onClick: () => void store.refreshOwnerState(),
                    },
                    tr("owner.refreshBtn", {}),
                  ),
                ],
              )
            : null,
          h(
            SettingsGroup,
            {
              title: tr("settings.groupQuickTitle", {}),
              description: tr("settings.groupQuickDesc", {}),
            },
            {
              action: () =>
                h(
                  ActionButton,
                  {
                    variant: "primary",
                    size: "sm",
                    "data-testid": "kfl-settings-open-studio",
                    onClick: () => store.openStudio(),
                  },
                  () => tr("settings.openStudioBtn", {}),
                ),
              default: () => [
                h(
                  SettingsRow,
                  {
                    title: tr("settings.backendTitle", {}),
                    hint: tr("settings.backendHint", {}),
                    status:
                      store.state.storage_backend === "keychain"
                        ? tr("studio.backendKeychain", {})
                        : tr("studio.backendFile", {}),
                    tone: "ok",
                  },
                  {
                    default: () =>
                      h(
                        ActionButton,
                        {
                          variant: "secondary",
                          size: "sm",
                          disabled: busy.value,
                          "data-testid": "kfl-settings-refresh-prompt",
                          onClick: () => void handleRefreshPrompt(),
                        },
                        () => tr("preview.refreshBtn", {}),
                      ),
                  },
                ),
                h(
                  SettingsRow,
                  {
                    title: tr("preview.pinLabel", {}),
                    hint: tr("preview.pinHint", {}),
                  },
                  {
                    default: () =>
                      h("label", { class: "kfl-checkbox-label" }, [
                        h("input", {
                          type: "checkbox",
                          checked: Boolean(store.state.pin_prompt_per_session),
                          disabled: busy.value,
                          "data-testid": "kfl-settings-pin-toggle",
                          onChange: () => void handleTogglePin(),
                        }),
                        h("span", null, tr("preview.pinLabel", {})),
                      ]),
                  },
                ),
              ],
            },
          ),

          h(
            SettingsGroup,
            {
              title: tr("settings.quickCredTitle", {}),
              description: tr("settings.quickCredDesc", {}),
            },
            {
              default: () => [
                h(
                  SettingsRow,
                  {
                    title: tr("creds.presetsLabel", {}),
                    hint: tr("creds.secretPlaceholder", {}),
                  },
                  {
                    default: () =>
                      h(
                        ActionButton,
                        {
                          variant: "primary",
                          size: "sm",
                          disabled: busy.value,
                          "data-testid": "kfl-settings-cred-save",
                          onClick: () => void handleQuickSaveCred(),
                        },
                        () => tr("creds.saveBtn", {}),
                      ),
                    detail: () =>
                      h("div", { class: "kfl-settings-cred-box" }, [
                        h("div", { class: "kfl-form-grid" }, [
                          h(
                            "select",
                            {
                              class: "kfl-select",
                              value: presetId.value,
                              "data-testid": "kfl-settings-cred-preset",
                              onChange: (ev) => onPresetChange(ev.target.value),
                            },
                            CREDENTIAL_PRESETS.map((p) =>
                              h("option", { key: p.id, value: p.id }, `${p.label} (${p.env_name})`),
                            ),
                          ),
                          h("input", {
                            type: "password",
                            autocomplete: "off",
                            class: "kfl-input",
                            value: secretVal.value,
                            placeholder: tr("creds.secretPlaceholder", {}),
                            "data-testid": "kfl-settings-cred-secret",
                            onInput: (ev) => {
                              secretVal.value = ev.target.value
                            },
                          }),
                        ]),
                        h("div", { class: "kfl-inline-checks" }, [
                          h("label", { class: "kfl-checkbox-label" }, [
                            h("input", {
                              type: "checkbox",
                              checked: enableLocal.value,
                              "data-testid": "kfl-settings-cred-local",
                              onChange: (ev) => {
                                enableLocal.value = Boolean(ev.target.checked)
                              },
                            }),
                            h("span", null, tr("creds.enableLocal", {})),
                          ]),
                          h("label", { class: "kfl-checkbox-label" }, [
                            h("input", {
                              type: "checkbox",
                              checked: forwardSsh.value,
                              "data-testid": "kfl-settings-cred-forward",
                              onChange: (ev) => {
                                forwardSsh.value = Boolean(ev.target.checked)
                              },
                            }),
                            h("span", null, tr("creds.forwardSsh", {})),
                          ]),
                        ]),
                        store.state.credentials.length > 0
                          ? h(
                              "ul",
                              { class: "kfl-settings-cred-list" },
                              store.state.credentials.map((c) =>
                                h("li", { key: c.env_name, class: "kfl-settings-cred-item" }, [
                                  h("strong", { class: "kfl-mono" }, c.env_name),
                                  h("span", { class: "kfl-muted" }, c.label || ""),
                                  h(
                                    "span",
                                    { class: ["kfl-badge", c.has_secret ? "kfl-badge--ok" : "kfl-badge--warn"] },
                                    c.has_secret ? c.masked_value || "****" : tr("creds.noSecret", {}),
                                  ),
                                ]),
                              ),
                            )
                          : null,
                      ]),
                  },
                ),
              ],
            },
          ),
        ])
    },
  })
}
