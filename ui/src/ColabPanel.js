import { computed, h, ref } from "vue"
import { confirm, notify } from "@kohakuterrarium/ui-sdk"
import {
  extractApiError,
  formatColabComputeUnits,
  formatColabHoursLeft,
  resolveColabLeaseTone,
} from "./utils.js"

const DEFAULT_GPUS = ["T4", "L4", "A100", "G4", "H100"]

// Created once per Studio so drafts survive tab switches.
export function createColabPanel(store, owner, tr) {
  const gpuOptions = computed(() => {
    const options = owner?.state?.value?.colab?.gpu_options ?? store.state.colab?.gpu_options
    return Array.isArray(options) && options.length ? options : DEFAULT_GPUS
  })
  const preferredGpu = ref("L4")
  const colabGpu = computed(() =>
    gpuOptions.value.includes(preferredGpu.value) ? preferredGpu.value : gpuOptions.value[0],
  )
  const colabHighMem = ref(false)
  const colabAlias = ref("colab")
  const colabMaxRetries = ref(2)
  const colabAcquiring = ref(false)
  const colabAdoptAliases = ref({})
  const colabAdoptingEndpoint = ref("")
  const colabExecCommands = ref({})
  const colabExecForward = ref({})
  const colabExecBusy = ref("")
  const colabExecResults = ref({})

  async function handleColabOpenLogin() {
    try {
      await store.colabOpenLogin()
      notify(tr("colab.toastLoginOpened", {}), "info")
    } catch (err) {
      notify(extractApiError(err, "Failed to open login window"), "error")
    }
  }

  async function handleColabFinishLogin() {
    try {
      await store.colabFinishLogin()
      notify(tr("colab.toastLoginDone", {}), "success")
    } catch (err) {
      notify(extractApiError(err, "Failed to complete login"), "error")
    }
  }

  async function handleColabCancelLogin() {
    try {
      await store.colabCancelLogin()
    } catch (err) {
      notify(extractApiError(err, "Cancel login failed"), "error")
    }
  }

  async function handleColabForgetLogin() {
    const ok = await confirm(tr("colab.forgetConfirm", {}), "Google Colab", {})
    if (!ok) return
    try {
      await store.colabForgetLogin()
    } catch (err) {
      notify(extractApiError(err, "Unlink failed"), "error")
    }
  }

  async function handleColabRefresh() {
    try {
      await store.colabRefreshStatus()
      notify(tr("colab.toastRefreshed", {}), "success")
    } catch (err) {
      notify(extractApiError(err, "Refresh Colab status failed"), "error")
    }
  }

  async function handleColabAcquire() {
    const gpu = colabGpu.value
    const alias = (colabAlias.value || "colab").trim() || "colab"
    const parsedRetries = Number.parseInt(String(colabMaxRetries.value), 10)
    const maxRetries = Number.isFinite(parsedRetries)
      ? Math.max(0, Math.min(5, parsedRetries))
      : 2
    const highMem = Boolean(colabHighMem.value)
    colabAcquiring.value = true
    try {
      await store.colabAcquire({
        gpu,
        high_mem: highMem,
        alias,
        max_retries: maxRetries,
      })
      notify(tr("colab.toastAcquired", { alias }), "success")
    } catch (err) {
      notify(extractApiError(err, "Colab GPU allocation failed"), "error")
    } finally {
      colabAcquiring.value = false
    }
  }

  async function handleColabAdopt(runtime) {
    if (!runtime || !runtime.endpoint) return
    const rawAlias = colabAdoptAliases.value[runtime.endpoint]
    const alias = (rawAlias !== undefined ? String(rawAlias) : "colab-web").trim() || "colab-web"
    colabAdoptingEndpoint.value = runtime.endpoint
    try {
      await store.colabAdopt({
        endpoint: runtime.endpoint,
        alias,
      })
      notify(tr("colab.toastAdopted", { alias }), "success")
    } catch (err) {
      notify(extractApiError(err, "Adopt Colab runtime failed"), "error")
    } finally {
      colabAdoptingEndpoint.value = ""
    }
  }

  async function handleColabDetach(lease) {
    if (!lease || !lease.lease_id) return
    try {
      await store.colabRelease({ lease_id: lease.lease_id, detach_only: true })
      notify(tr("colab.toastDetached", { alias: lease.alias || "colab" }), "success")
    } catch (err) {
      notify(extractApiError(err, "Detach failed"), "error")
    }
  }

  async function handleColabRelease(lease) {
    if (!lease || !lease.lease_id) return
    const ok = await confirm(
      tr("colab.releaseConfirm", { alias: lease.alias || "colab" }),
      lease.alias || "colab",
      {},
    )
    if (!ok) return
    try {
      await store.colabRelease({ lease_id: lease.lease_id })
      notify(tr("colab.toastReleased", { alias: lease.alias || "colab" }), "success")
    } catch (err) {
      notify(extractApiError(err, "Release failed"), "error")
    }
  }

  async function handleColabExec(lease) {
    if (!lease || !lease.lease_id) return
    const cmd = String(colabExecCommands.value[lease.lease_id] ?? "nvidia-smi").trim()
    if (!cmd) {
      notify(tr("colab.errExecEmpty", {}), "warning")
      return
    }
    colabExecBusy.value = lease.lease_id
    try {
      const forward = Boolean(colabExecForward.value[lease.lease_id])
      const res = await store.colabExec({
        lease_id: lease.lease_id,
        command: cmd,
        forward_credentials: forward,
      })
      colabExecResults.value = {
        ...colabExecResults.value,
        [lease.lease_id]: res,
      }
      return res
    } catch (err) {
      notify(extractApiError(err, "Colab execution failed"), "error")
    } finally {
      colabExecBusy.value = ""
    }
  }

  return function renderColabTab() {
    const colab = store.state.colab || {}
    const quota = colab.quota || {}
    const leases = Array.isArray(colab.leases) ? colab.leases : []
    const externalRuntimes = Array.isArray(colab.external_runtimes)
      ? colab.external_runtimes
      : []
    const authState = colab.auth_state || "unauthenticated"
    const tierMap = {
      unknown: tr("colab.tierUnknown", {}),
      free: tr("colab.tierFree", {}),
      pro: tr("colab.tierPro", {}),
      pro_plus: tr("colab.tierProPlus", {}),
      payg: tr("colab.tierPayg", {}),
    }
    const authLabelMap = {
      unauthenticated: tr("colab.authUnauthenticated", {}),
      logging_in: tr("colab.authLoggingIn", {}),
      authenticated: tr("colab.authAuthenticated", {}),
      error: tr("colab.authError", {}),
    }
    const authToneMap = {
      unauthenticated: "muted",
      logging_in: "warn",
      authenticated: "ok",
      error: "danger",
    }

    const balanceNum = quota.balance_cu !== null && quota.balance_cu !== undefined ? Number(quota.balance_cu) : null
    const balancePct = balanceNum !== null && Number.isFinite(balanceNum) ? Math.max(0, Math.min(100, (balanceNum / 100) * 100)) : 0
    const activeRuntimesCount =
      quota.active_assignments !== null && quota.active_assignments !== undefined
        ? quota.active_assignments
        : leases.filter((item) => item && item.state !== "released").length

    return h("div", { class: "kfl-pane", "data-testid": "kfl-pane-colab" }, [
      !colab.enabled
        ? h("div", { class: "kfl-empty-panel", "data-testid": "kfl-colab-disabled" }, tr("colab.disabledNotice", {}))
        : null,

      h("section", { class: "kfl-colab-auth-card" }, [
        h("div", { class: "kfl-colab-auth-head" }, [
          h("div", { class: "kfl-colab-title-group" }, [
            h("div", { class: "kfl-colab-title-row" }, [
              h("h3", { class: "kfl-section-title" }, tr("colab.title", {})),
              h(
                "span",
                {
                  class: ["kfl-badge", `kfl-badge--${authToneMap[authState] || "muted"}`],
                  "data-testid": "kfl-colab-auth-badge",
                },
                authLabelMap[authState] || tr("colab.authUnauthenticated", {}),
              ),
              h(
                "span",
                { class: "kfl-badge kfl-badge--info", "data-testid": "kfl-colab-tier-badge" },
                tr("colab.tierLabel", { tier: tierMap[quota.tier] || tr("colab.tierUnknown", {}) }),
              ),
            ]),
            h("p", { class: "kfl-muted kfl-colab-subtitle" }, tr("colab.subtitle", {})),
          ]),
          h("div", { class: "kfl-colab-auth-actions" }, [
            authState === "logging_in"
              ? [
                  h(
                    "button",
                    {
                      type: "button",
                      class: "kfl-btn kfl-btn--sm kfl-btn--primary",
                      disabled: store.state.busy || !colab.enabled,
                      "data-testid": "kfl-colab-finish-login",
                      onClick: () => handleColabFinishLogin(),
                    },
                    tr("colab.finishLoginBtn", {}),
                  ),
                  h(
                    "button",
                    {
                      type: "button",
                      class: "kfl-btn kfl-btn--sm",
                      disabled: store.state.busy,
                      "data-testid": "kfl-colab-cancel-login",
                      onClick: () => handleColabCancelLogin(),
                    },
                    tr("colab.cancelLoginBtn", {}),
                  ),
                ]
              : authState === "authenticated"
                ? [
                    h(
                      "button",
                      {
                        type: "button",
                        class: "kfl-btn kfl-btn--sm kfl-btn--primary",
                        disabled: store.state.busy || !colab.enabled,
                        "data-testid": "kfl-colab-refresh",
                        onClick: () => handleColabRefresh(),
                      },
                      tr("colab.refreshBtn", {}),
                    ),
                    h(
                      "button",
                      {
                        type: "button",
                        class: "kfl-btn kfl-btn--sm kfl-btn--danger",
                        disabled: store.state.busy || !colab.enabled,
                        "data-testid": "kfl-colab-forget",
                        onClick: () => handleColabForgetLogin(),
                      },
                      tr("colab.forgetBtn", {}),
                    ),
                  ]
                : [
                    h(
                      "button",
                      {
                        type: "button",
                        class: "kfl-btn kfl-btn--sm kfl-btn--primary",
                        disabled: store.state.busy || !colab.enabled,
                        "data-testid": "kfl-colab-open-login",
                        onClick: () => handleColabOpenLogin(),
                      },
                      tr("colab.openLoginBtn", {}),
                    ),
                    h(
                      "button",
                      {
                        type: "button",
                        class: "kfl-btn kfl-btn--sm",
                        disabled: store.state.busy || !colab.enabled,
                        "data-testid": "kfl-colab-refresh",
                        onClick: () => handleColabRefresh(),
                      },
                      tr("colab.refreshBtn", {}),
                    ),
                  ],
          ]),
        ]),
        authState === "logging_in"
          ? h("div", { class: "kfl-colab-notice kfl-colab-notice--warn" }, tr("colab.loggingInHint", {}))
          : null,
        colab.last_error
          ? h("div", { class: "kfl-error-banner", "data-testid": "kfl-colab-error" }, colab.last_error)
          : null,
      ]),

      h("section", { class: "kfl-colab-kpi-grid", "data-testid": "kfl-colab-kpi-grid" }, [
        h("div", { class: "kfl-colab-kpi-card" }, [
          h("span", { class: "kfl-label" }, tr("colab.quotaBalance", {})),
          h(
            "strong",
            { class: "kfl-colab-kpi-val", "data-testid": "kfl-colab-balance" },
            formatColabComputeUnits(quota.balance_cu, "CU"),
          ),
          h("div", { class: "kfl-colab-progress-track" }, [
            h("div", {
              class: "kfl-colab-progress-fill",
              style: { width: `${balancePct}%` },
            }),
          ]),
          quota.stale
            ? h("span", { class: "kfl-colab-hint kfl-colab-hint--warn" }, tr("colab.quotaStale", {}))
            : h("span", { class: "kfl-colab-hint" }, tr("colab.quotaSource", { source: quota.source || "none" })),
        ]),
        h("div", { class: "kfl-colab-kpi-card" }, [
          h("span", { class: "kfl-label" }, tr("colab.quotaBurnRate", {})),
          h(
            "strong",
            { class: "kfl-colab-kpi-val", "data-testid": "kfl-colab-burn-rate" },
            quota.burn_rate_cu_per_hour !== null && quota.burn_rate_cu_per_hour !== undefined
              ? formatColabComputeUnits(quota.burn_rate_cu_per_hour, "CU/h")
              : "0.00 CU/h",
          ),
          h("span", { class: "kfl-colab-hint" }, tr("colab.quotaBurnHint", {})),
        ]),
        h("div", { class: "kfl-colab-kpi-card" }, [
          h("span", { class: "kfl-label" }, tr("colab.quotaHoursLeft", {})),
          h(
            "strong",
            { class: "kfl-colab-kpi-val", "data-testid": "kfl-colab-hours-left" },
            formatColabHoursLeft(quota.estimated_hours_left, "h"),
          ),
          h("span", { class: "kfl-colab-hint" }, quota.observed_at || "--"),
        ]),
        h("div", { class: "kfl-colab-kpi-card" }, [
          h("span", { class: "kfl-label" }, tr("colab.quotaActiveRuntimes", {})),
          h(
            "strong",
            { class: "kfl-colab-kpi-val", "data-testid": "kfl-colab-active-count" },
            String(activeRuntimesCount),
          ),
          h("span", { class: "kfl-colab-hint" }, colab.account_hint || "--"),
        ]),
      ]),

      h("section", { class: "kfl-colab-acquire-card" }, [
        h("h3", { class: "kfl-section-title" }, tr("colab.acquireTitle", {})),
        h("div", { class: "kfl-colab-acquire-row" }, [
          h("label", { class: "kfl-field kfl-colab-field-gpu" }, [
            h("span", { class: "kfl-label" }, tr("colab.gpuLabel", {})),
            h(
              "select",
              {
                class: "kfl-select",
                value: colabGpu.value,
                disabled: store.state.busy || colabAcquiring.value || !colab.enabled,
                "data-testid": "kfl-colab-gpu-select",
                onChange: (ev) => {
                  preferredGpu.value = ev.target.value
                },
              },
              gpuOptions.value.map((gpu) =>
                h(
                  "option",
                  { key: gpu, value: gpu },
                  DEFAULT_GPUS.includes(gpu) ? tr(`colab.gpu${gpu}`, {}) : gpu,
                ),
              ),
            ),
          ]),
          h("label", { class: "kfl-field kfl-colab-field-alias" }, [
            h("span", { class: "kfl-label" }, tr("colab.aliasLabel", {})),
            h("input", {
              type: "text",
              class: "kfl-input kfl-mono",
              value: colabAlias.value,
              placeholder: tr("colab.aliasPlaceholder", {}),
              disabled: store.state.busy || colabAcquiring.value || !colab.enabled,
              "data-testid": "kfl-colab-alias-input",
              onInput: (ev) => {
                colabAlias.value = ev.target.value
              },
            }),
          ]),
          h("label", { class: "kfl-field kfl-colab-field-retries" }, [
            h("span", { class: "kfl-label" }, tr("colab.retriesLabel", {})),
            h(
              "select",
              {
                class: "kfl-select",
                value: String(colabMaxRetries.value),
                disabled: store.state.busy || colabAcquiring.value || !colab.enabled,
                "data-testid": "kfl-colab-retries",
                onChange: (ev) => {
                  const parsed = Number.parseInt(String(ev.target.value), 10)
                  colabMaxRetries.value = Number.isFinite(parsed)
                    ? Math.max(0, Math.min(5, parsed))
                    : 2
                },
              },
              [0, 1, 2, 3, 4, 5].map((n) => h("option", { value: String(n) }, String(n))),
            ),
          ]),
          h("label", { class: "kfl-checkbox-label kfl-colab-high-mem-label" }, [
            h("input", {
              type: "checkbox",
              checked: Boolean(colabHighMem.value),
              disabled: store.state.busy || colabAcquiring.value || !colab.enabled,
              "data-testid": "kfl-colab-high-mem",
              onChange: (ev) => {
                colabHighMem.value = Boolean(ev.target.checked)
              },
            }),
            h("span", null, tr("colab.highMemLabel", {})),
          ]),
          h(
            "button",
            {
              type: "button",
              class: "kfl-btn kfl-btn--sm kfl-btn--primary kfl-colab-acquire-btn",
              disabled:
                store.state.busy ||
                colabAcquiring.value ||
                !colab.enabled ||
                authState !== "authenticated",
              "data-testid": "kfl-colab-acquire-btn",
              onClick: () => handleColabAcquire(),
            },
            colabAcquiring.value ? tr("colab.acquiringBtn", {}) : tr("colab.acquireBtn", {}),
          ),
        ]),
      ]),

      authState === "authenticated" && externalRuntimes.length > 0
        ? h("section", { class: "kfl-colab-acquire-card", "data-testid": "kfl-colab-adopt-card" }, [
            h("h3", { class: "kfl-section-title" }, tr("colab.adoptTitle", {})),
            h(
              "div",
              { class: "kfl-colab-adopt-list" },
              externalRuntimes.map((runtime) => {
                const hwLabel = runtime.accelerator || runtime.variant || "CPU"
                const isHighRam = String(runtime.shape || "").toLowerCase() === "hm"
                const shortEndpoint =
                  runtime.endpoint.length > 32
                    ? `${runtime.endpoint.slice(0, 29)}...`
                    : runtime.endpoint
                const adoptAlias =
                  colabAdoptAliases.value[runtime.endpoint] !== undefined
                    ? colabAdoptAliases.value[runtime.endpoint]
                    : "colab-web"
                const isAdopting = colabAdoptingEndpoint.value === runtime.endpoint
                return h(
                  "div",
                  {
                    key: runtime.endpoint,
                    class: "kfl-colab-adopt-row",
                    "data-testid": `kfl-colab-external-${runtime.endpoint}`,
                  },
                  [
                    h("div", { class: "kfl-colab-adopt-info" }, [
                      h("span", { class: "kfl-badge kfl-badge--ok" }, hwLabel),
                      isHighRam
                        ? h("span", { class: "kfl-badge kfl-badge--info" }, tr("colab.highMemBadge", {}))
                        : runtime.shape
                          ? h("span", { class: "kfl-badge kfl-badge--muted" }, runtime.shape)
                          : null,
                      h(
                        "span",
                        {
                          class: "kfl-mono kfl-muted kfl-colab-endpoint",
                          title: runtime.endpoint,
                        },
                        shortEndpoint,
                      ),
                    ]),
                    h("div", { class: "kfl-colab-adopt-actions" }, [
                      h("input", {
                        type: "text",
                        class: "kfl-input kfl-input--sm kfl-mono kfl-colab-adopt-alias",
                        value: adoptAlias,
                        placeholder: tr("colab.adoptAliasPlaceholder", {}),
                        disabled: store.state.busy || isAdopting || !colab.enabled,
                        "data-testid": `kfl-colab-adopt-alias-${runtime.endpoint}`,
                        onInput: (ev) => {
                          colabAdoptAliases.value = {
                            ...colabAdoptAliases.value,
                            [runtime.endpoint]: ev.target.value,
                          }
                        },
                      }),
                      h(
                        "button",
                        {
                          type: "button",
                          class: "kfl-btn kfl-btn--sm kfl-btn--primary",
                          disabled: store.state.busy || isAdopting || !colab.enabled,
                          "data-testid": `kfl-colab-adopt-${runtime.endpoint}`,
                          onClick: () => handleColabAdopt(runtime),
                        },
                        isAdopting ? tr("colab.adoptingBtn", {}) : tr("colab.adoptBtn", {}),
                      ),
                    ]),
                  ],
                )
              }),
            ),
          ])
        : null,

      h("section", { class: "kfl-colab-leases-wrap" }, [
        h("h3", { class: "kfl-section-title" }, tr("colab.leasesTitle", {})),
        leases.length === 0
          ? h("div", { class: "kfl-empty-panel", "data-testid": "kfl-colab-leases-empty" }, tr("colab.leasesEmpty", {}))
          : h(
              "div",
              { class: "kfl-colab-lease-list", "data-testid": "kfl-colab-lease-list" },
              leases.map((lease) => {
                const tone = resolveColabLeaseTone(lease.state)
                const canExec = lease.state === "kernel_ready" || lease.state === "ready"
                const canRelease = lease.state !== "released"
                const execOut = colabExecResults.value[lease.lease_id]
                const isRunningExec = colabExecBusy.value === lease.lease_id
                const currentCmd =
                  colabExecCommands.value[lease.lease_id] !== undefined
                    ? colabExecCommands.value[lease.lease_id]
                    : "nvidia-smi"
                return h(
                  "article",
                  {
                    key: lease.lease_id || lease.alias,
                    class: "kfl-colab-lease-card",
                    "data-testid": `kfl-colab-lease-${lease.lease_id}`,
                  },
                  [
                    h("header", { class: "kfl-node-head" }, [
                      h("div", { class: "kfl-node-title-row" }, [
                        h("span", { class: ["kfl-dot", `kfl-dot--${tone}`] }),
                        h("strong", { class: "kfl-node-alias kfl-mono" }, lease.alias || "colab"),
                        h(
                          "span",
                          { class: "kfl-badge kfl-badge--info" },
                          tr("colab.leaseRequested", {
                            gpu: lease.requested_gpu || (lease.adopted ? "CPU" : "T4"),
                          }),
                        ),
                        lease.actual_gpu
                          ? h("span", { class: "kfl-badge kfl-badge--ok" }, lease.actual_gpu)
                          : null,
                        lease.high_mem
                          ? h("span", { class: "kfl-badge kfl-badge--info" }, tr("colab.highMemBadge", {}))
                          : null,
                        lease.adopted
                          ? h(
                              "span",
                              {
                                class: "kfl-badge kfl-badge--warn",
                                "data-testid": "kfl-colab-adopted-badge",
                              },
                              tr("colab.adoptedBadge", {}),
                            )
                          : null,
                      ]),
                      h("span", { class: ["kfl-badge", `kfl-badge--${tone}`] }, String(lease.state || "").toUpperCase()),
                    ]),
                    h("div", { class: "kfl-colab-lease-meta" }, [
                      h("span", { class: "kfl-mono kfl-muted" }, tr("colab.leaseTransport", { transport: lease.transport || "kernel" })),
                      lease.updated_at ? h("span", { class: "kfl-mono kfl-muted" }, lease.updated_at) : null,
                    ]),
                    lease.last_error
                      ? h("div", { class: "kfl-error-banner" }, lease.last_error)
                      : null,
                    canExec
                      ? h("div", { class: "kfl-colab-exec-box" }, [
                          h("div", { class: "kfl-colab-exec-row" }, [
                            h("input", {
                              type: "text",
                              class: "kfl-input kfl-input--sm kfl-mono",
                              value: currentCmd,
                              placeholder: tr("colab.execPlaceholder", {}),
                              disabled: isRunningExec,
                              "data-testid": `kfl-colab-exec-input-${lease.lease_id}`,
                              onInput: (ev) => {
                                colabExecCommands.value = {
                                  ...colabExecCommands.value,
                                  [lease.lease_id]: ev.target.value,
                                }
                              },
                            }),
                            h("label", { class: "kfl-checkbox-label" }, [
                              h("input", {
                                type: "checkbox",
                                checked: Boolean(colabExecForward.value[lease.lease_id]),
                                disabled: isRunningExec,
                                "data-testid": `kfl-colab-exec-forward-${lease.lease_id}`,
                                onChange: (ev) => {
                                  colabExecForward.value = {
                                    ...colabExecForward.value,
                                    [lease.lease_id]: Boolean(ev.target.checked),
                                  }
                                },
                              }),
                              h("span", null, tr("colab.execForwardCreds", {})),
                            ]),
                            h(
                              "button",
                              {
                                type: "button",
                                class: "kfl-btn kfl-btn--xs kfl-btn--primary",
                                disabled: isRunningExec,
                                "data-testid": `kfl-colab-exec-run-${lease.lease_id}`,
                                onClick: () => handleColabExec(lease),
                              },
                              isRunningExec ? tr("colab.execRunning", {}) : tr("colab.execRunBtn", {}),
                            ),
                          ]),
                          execOut
                            ? h("div", { class: "kfl-colab-exec-out", "data-testid": `kfl-colab-exec-out-${lease.lease_id}` }, [
                                h(
                                  "div",
                                  { class: "kfl-colab-exec-status" },
                                  tr("colab.execExit", {
                                    code: execOut.exit_code !== undefined ? execOut.exit_code : -1,
                                    ms: execOut.duration_ms !== undefined ? execOut.duration_ms : 0,
                                  }),
                                ),
                                execOut.stdout ? h("pre", { class: "kfl-prompt-box" }, execOut.stdout) : null,
                                execOut.stderr
                                  ? h("pre", { class: "kfl-prompt-box kfl-colab-exec-stderr" }, execOut.stderr)
                                  : null,
                              ])
                            : null,
                        ])
                      : null,
                    canRelease
                      ? h("div", { class: "kfl-node-actions" }, [
                          lease.adopted
                            ? h(
                                "button",
                                {
                                  type: "button",
                                  class: "kfl-btn kfl-btn--xs",
                                  disabled: store.state.busy || lease.state === "release_pending",
                                  "data-testid": `kfl-colab-detach-${lease.lease_id}`,
                                  onClick: () => handleColabDetach(lease),
                                },
                                tr("colab.detachBtn", {}),
                              )
                            : null,
                          h(
                            "button",
                            {
                              type: "button",
                              class: "kfl-btn kfl-btn--xs kfl-btn--danger",
                              disabled: store.state.busy || lease.state === "release_pending",
                              "data-testid": `kfl-colab-release-${lease.lease_id}`,
                              onClick: () => handleColabRelease(lease),
                            },
                            tr("colab.releaseBtn", {}),
                          ),
                        ])
                      : null,
                  ],
                )
              }),
            ),
      ]),
    ])
  }
}
