/**
 * Statusbar pill ("fleet-status"), v2 Shell floating dock overlay ("stage"),
 * and SSH Fleet Quick Switch popover with inline Quick Swap & Bootstrap for kohaku-fleet.
 */

import { Teleport, computed, defineComponent, h, onBeforeUnmount, onMounted, ref } from "vue"
import { notify, useLocale, useOwner } from "@kohakuterrarium/ui-sdk"

import { translateFleetText } from "./i18n.js"
import {
  extractApiError,
  formatCompactFleetDockBadge,
  formatDockHeadline,
  resolveNodeStatusTone,
  sortNodesForDisplay,
} from "./utils.js"

const DOCK_SLOT_ATTR = "kfl-dock-slot"

function iconServer() {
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
      h("rect", { x: "2", y: "3", width: "20", height: "8", rx: "2", ry: "2" }),
      h("rect", { x: "2", y: "13", width: "20", height: "8", rx: "2", ry: "2" }),
      h("line", { x1: "6", y1: "7", x2: "6.01", y2: "7" }),
      h("line", { x1: "6", y1: "17", x2: "6.01", y2: "17" }),
    ],
  )
}

function iconStar(filled) {
  return h(
    "svg",
    {
      viewBox: "0 0 24 24",
      width: "13",
      height: "13",
      fill: filled ? "currentColor" : "none",
      stroke: "currentColor",
      "stroke-width": "2",
      "stroke-linecap": "round",
      "stroke-linejoin": "round",
      "aria-hidden": "true",
    },
    [
      h("polygon", {
        points:
          "12 2 15.09 8.26 22 9.27 17 14.14 18.18 21.02 12 17.77 5.82 21.02 7 14.14 2 9.27 8.91 8.26 12 2",
      }),
    ],
  )
}

function isElementVisible(el) {
  if (!el || el.isConnected === false) return false
  if (el.style && el.style.display === "none") return false
  if (el.offsetParent !== undefined && el.offsetParent !== null) return true
  if (typeof el.getClientRects === "function") {
    const rects = el.getClientRects()
    if (!rects || rects.length === 0) return false
    if (typeof el.getBoundingClientRect === "function") {
      const box = el.getBoundingClientRect()
      if (box && box.width === 0 && box.height === 0) return false
    }
    return true
  }
  if (el.offsetParent === null) return false
  return true
}

function findDockPillBar(dockEl) {
  if (!dockEl || !dockEl.children) return null
  for (const child of dockEl.children) {
    const className = typeof child.className === "string" ? child.className : ""
    const hasFloat =
      (child.classList && child.classList.contains("kt-v2-float")) ||
      className.split(/\s+/).includes("kt-v2-float")
    const dataTest = typeof child.getAttribute === "function" ? child.getAttribute("data-test") : null
    if (hasFloat && dataTest !== "v2-dock-more-menu") {
      return child
    }
  }
  return null
}

function findVisibleDockPillBar(doc) {
  if (!doc || typeof doc.querySelectorAll !== "function") return null
  const docks = doc.querySelectorAll('[data-test="v2-dock"]')
  let fallbackBar = null
  for (const dock of docks) {
    const bar = findDockPillBar(dock)
    if (!bar) continue
    if (isElementVisible(dock)) return bar
    if (!fallbackBar) fallbackBar = bar
  }
  return fallbackBar
}

function createQuickPopoverState(store) {
  const owner = useOwner()
  const unregisterOwner = store.registerOwner(owner)
  let locale = ref("en")
  try {
    locale = useLocale()
  } catch (_err) {
    locale = ref("en")
  }
  const tr = (key, params) => translateFleetText(locale.value, key, params)

  const open = ref(false)
  const swapAlias = ref("")
  const swapCmdDraft = ref("")
  const swapPwdDraft = ref("")
  const swapBusy = ref(false)
  const pillEl = ref(null)
  const popoverEl = ref(null)
  const popoverStyle = ref({ position: "fixed", right: "16px", bottom: "56px", zIndex: "2465" })

  const sortedNodes = computed(() => sortNodesForDisplay(store.state.nodes))
  const colab = computed(() => store.state.colab || {})
  const liveColabLeases = computed(() =>
    Array.isArray(colab.value.leases)
      ? colab.value.leases.filter((l) => l && l.state !== "released")
      : [],
  )
  const headline = computed(() =>
    formatDockHeadline(store.state.overview, tr("dock.idle", {}), tr("dock.keysUnit", {})),
  )
  const dockBadgeText = computed(() => formatCompactFleetDockBadge(store.state.overview))
  const pillTone = computed(() => {
    if (store.state.overview.active_node_count > 0 || liveColabLeases.value.length > 0) {
      return "ok"
    }
    if (store.state.ownerError || store.state.ownerStatus === "error") {
      return "danger"
    }
    return "muted"
  })

  function updateAnchor() {
    if (!pillEl.value || typeof window === "undefined" || typeof pillEl.value.getBoundingClientRect !== "function") {
      return
    }
    const rect = pillEl.value.getBoundingClientRect()
    const vw = window.innerWidth || 1280
    const vh = window.innerHeight || 800
    const width = Math.min(400, Math.max(280, vw - 24))
    const rightPx = Math.max(12, Math.min(vw - width - 12, Math.round(vw - rect.right)))
    const bottomPx = Math.max(28, Math.round(vh - rect.top + 8))
    popoverStyle.value = {
      position: "fixed",
      right: `${rightPx}px`,
      bottom: `${bottomPx}px`,
      zIndex: "2465",
    }
  }

  function togglePopover(ev) {
    if (ev && typeof ev.stopPropagation === "function") ev.stopPropagation()
    if (!open.value) {
      updateAnchor()
      open.value = true
    } else {
      open.value = false
    }
  }

  function onDocPointerDown(ev) {
    if (!open.value || !ev || !ev.target) return
    if (pillEl.value && pillEl.value.contains(ev.target)) return
    if (popoverEl.value && popoverEl.value.contains(ev.target)) return
    open.value = false
  }

  function onWinKeydown(ev) {
    if (open.value && ev && ev.key === "Escape") {
      open.value = false
    }
  }

  function onWinResize() {
    if (open.value) updateAnchor()
  }

  function bindListeners() {
    if (typeof document !== "undefined") {
      document.addEventListener("pointerdown", onDocPointerDown, true)
    }
    if (typeof window !== "undefined") {
      window.addEventListener("keydown", onWinKeydown)
      window.addEventListener("resize", onWinResize)
    }
  }

  function unbindListeners() {
    if (typeof document !== "undefined") {
      document.removeEventListener("pointerdown", onDocPointerDown, true)
    }
    if (typeof window !== "undefined") {
      window.removeEventListener("keydown", onWinKeydown)
      window.removeEventListener("resize", onWinResize)
    }
    unregisterOwner()
  }

  async function handleToggleNode(alias, patch) {
    try {
      await store.toggleNode({ alias, ...patch })
    } catch (err) {
      notify(extractApiError(err, "Toggle node failed"), "error")
    }
  }

  async function handleInlineSwap(alias) {
    const raw = swapCmdDraft.value.trim()
    if (!raw) return
    swapBusy.value = true
    try {
      await store.quickSwapNode({ alias, raw_ssh_cmd: raw })
      notify(tr("toast.swapped", { alias }), "success")
      swapCmdDraft.value = ""
    } catch (err) {
      notify(extractApiError(err, "Quick swap failed"), "error")
    } finally {
      swapBusy.value = false
    }
  }

  async function handleInlineBootstrap(alias) {
    swapBusy.value = true
    const pwd = swapPwdDraft.value
    swapPwdDraft.value = ""
    try {
      const res = await store.bootstrapNode({
        alias,
        ...(pwd ? { password: pwd } : {}),
        sync_env_file: false,
      })
      if (res && res.ok) {
        if (res.auth_mode === "password_vault") {
          notify(tr("modal.bootstrapGatewayVaultOk", {}), "success")
        } else {
          notify(tr("toast.bootstrapped", { alias }), "success")
        }
      } else {
        notify((res && res.detail) || "Bootstrap failed", "warning")
      }
    } catch (err) {
      notify(extractApiError(err, "Bootstrap failed"), "error")
    } finally {
      swapBusy.value = false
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

  function renderPill(extraClass) {
    const isDockCompact = typeof extraClass === "string" && extraClass.includes("kfl-status-pill--dock")
    const fullTitle = `${tr("status.title", {})} · ${headline.value}`
    const children = [
      h("span", { class: ["kfl-dot", `kfl-dot--${pillTone.value}`] }),
      iconServer(),
    ]
    if (isDockCompact) {
      if (dockBadgeText.value) {
        children.push(h("span", { class: "kfl-dock-count" }, dockBadgeText.value))
      } else if (liveColabLeases.value.length > 0) {
        children.push(h("span", { class: "kfl-dock-count" }, `${liveColabLeases.value.length}C`))
      }
    } else {
      const colabSuffix =
        liveColabLeases.value.length > 0 ? ` · ${liveColabLeases.value.length} Colab` : ""
      children.push(h("span", { class: "kfl-status-label" }, `${headline.value}${colabSuffix}`))
    }

    return h(
      "button",
      {
        ref: pillEl,
        type: "button",
        class: [
          "kfl-status-pill",
          `kfl-status-pill--${pillTone.value}`,
          isDockCompact ? "kfl-status-pill--compact" : "",
          extraClass,
        ],
        title: isDockCompact ? fullTitle : tr("status.title", {}),
        "aria-label": isDockCompact ? fullTitle : tr("status.title", {}),
        "aria-expanded": open.value ? "true" : "false",
        "data-testid": "kfl-status-pill",
        onClick: togglePopover,
      },
      children,
    )
  }

  function renderPopover() {
    if (!open.value) return null
    return h(Teleport, { to: "body" }, [
      h(
        "section",
        {
          ref: popoverEl,
          class: "kfl-status-popover",
          style: popoverStyle.value,
          "data-testid": "kfl-status-popover",
        },
        [
          h("header", { class: "kfl-popover-head" }, [
            h("div", { class: "kfl-popover-title-wrap" }, [
              h("span", { class: "kfl-popover-title" }, tr("dock.popoverTitle", {})),
              h("span", { class: "kfl-popover-subline" }, headline.value),
            ]),
            h(
              "span",
              { class: "kfl-badge kfl-badge--info" },
              store.state.storage_backend === "keychain"
                ? tr("studio.backendKeychain", {})
                : tr("studio.backendFile", {}),
            ),
          ]),
          sortedNodes.value.length === 0
            ? store.state.ownerStatus === "loading"
              ? h(
                  "div",
                  {
                    class: "kfl-popover-empty",
                    role: "status",
                    "data-testid": "kfl-pop-owner-loading",
                  },
                  tr("owner.loadingHint", {}),
                )
              : store.state.ownerError || store.state.ownerStatus === "error"
                ? h(
                    "div",
                    {
                      class: "kfl-popover-empty",
                      role: "alert",
                      "data-testid": "kfl-pop-owner-error",
                    },
                    [
                      h("div", { class: "kfl-error-banner kfl-error-banner--row" }, [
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
                            "data-testid": "kfl-pop-owner-refresh-btn",
                            onClick: () => void store.refreshOwnerState(),
                          },
                          tr("owner.refreshBtn", {}),
                        ),
                      ]),
                    ],
                  )
                : h("div", { class: "kfl-popover-empty" }, tr("dock.emptyNodes", {}))
            : h(
                "ul",
                { class: "kfl-pop-node-list" },
                sortedNodes.value.map((node) => {
                  const isSwapping = swapAlias.value === node.alias
                  const tone = resolveNodeStatusTone(node.last_status)
                  return h("li", { key: node.alias, class: "kfl-pop-node" }, [
                    h("div", { class: "kfl-pop-node-row" }, [
                      h("input", {
                        type: "checkbox",
                        checked: Boolean(node.active),
                        disabled: store.state.busy,
                        "data-testid": `kfl-pop-active-${node.alias}`,
                        onChange: () => void handleToggleNode(node.alias, { active: !node.active }),
                      }),
                      h("span", { class: ["kfl-dot", `kfl-dot--${tone}`] }),
                      h("div", { class: "kfl-pop-node-info" }, [
                        h("div", { class: "kfl-pop-node-name" }, [
                          h("strong", null, node.alias),
                          node.gpu_label
                            ? h("span", { class: "kfl-muted" }, ` · ${node.gpu_label}`)
                            : null,
                        ]),
                        h("div", { class: "kfl-mono kfl-muted" }, `${node.user}@${node.host}:${node.port}`),
                      ]),
                      h("div", { class: "kfl-pop-node-btns" }, [
                        h(
                          "button",
                          {
                            type: "button",
                            class: ["kfl-icon-btn", node.is_primary ? "is-primary" : ""],
                            title: tr("nodes.actionPrimary", {}),
                            "data-testid": `kfl-pop-primary-${node.alias}`,
                            onClick: () =>
                              void handleToggleNode(node.alias, {
                                active: true,
                                is_primary: !node.is_primary,
                              }),
                          },
                          [iconStar(Boolean(node.is_primary))],
                        ),
                        h(
                          "button",
                          {
                            type: "button",
                            class: ["kfl-btn kfl-btn--xs", isSwapping ? "kfl-btn--active" : ""],
                            "data-testid": `kfl-pop-swap-btn-${node.alias}`,
                            onClick: () => {
                              swapAlias.value = isSwapping ? "" : node.alias
                              swapCmdDraft.value = ""
                              swapPwdDraft.value = ""
                            },
                          },
                          tr("dock.swap", {}),
                        ),
                      ]),
                    ]),
                    isSwapping
                      ? h("div", { class: "kfl-pop-swap-box", "data-testid": `kfl-pop-swap-box-${node.alias}` }, [
                          h("div", { class: "kfl-pop-swap-row" }, [
                            h("input", {
                              type: "text",
                              class: "kfl-input kfl-input--sm",
                              value: swapCmdDraft.value,
                              placeholder: tr("dock.swapPlaceholder", {}),
                              "data-testid": "kfl-pop-swap-cmd",
                              onInput: (ev) => {
                                swapCmdDraft.value = ev.target.value
                              },
                            }),
                            h(
                              "button",
                              {
                                type: "button",
                                class: "kfl-btn kfl-btn--xs kfl-btn--primary",
                                disabled: swapBusy.value || !swapCmdDraft.value.trim(),
                                "data-testid": "kfl-pop-swap-submit",
                                onClick: () => void handleInlineSwap(node.alias),
                              },
                              tr("dock.swapSubmit", {}),
                            ),
                          ]),
                          h("div", { class: "kfl-pop-swap-row" }, [
                            h("input", {
                              type: "password",
                              autocomplete: "off",
                              class: "kfl-input kfl-input--sm",
                              value: swapPwdDraft.value,
                              placeholder: tr("dock.swapPwdPlaceholder", {}),
                              "data-testid": "kfl-pop-swap-pwd",
                              onInput: (ev) => {
                                swapPwdDraft.value = ev.target.value
                              },
                            }),
                            h(
                              "button",
                              {
                                type: "button",
                                class: "kfl-btn kfl-btn--xs",
                                disabled: swapBusy.value,
                                "data-testid": "kfl-pop-swap-bootstrap",
                                onClick: () => void handleInlineBootstrap(node.alias),
                              },
                              tr("dock.swapBootstrap", {}),
                            ),
                          ]),
                        ])
                      : null,
                  ])
                }),
              ),
          h("footer", { class: "kfl-popover-foot" }, [
            h(
              "button",
              {
                type: "button",
                class: "kfl-btn kfl-btn--primary kfl-btn--sm",
                "data-testid": "kfl-status-open-studio",
                onClick: () => {
                  open.value = false
                  store.openStudio()
                },
              },
              tr("dock.openStudio", {}),
            ),
            h(
              "button",
              {
                type: "button",
                class: "kfl-btn kfl-btn--sm",
                disabled: store.state.busy,
                "data-testid": "kfl-status-refresh-prompt",
                onClick: () => void handleRefreshPrompt(),
              },
              tr("dock.refreshPrompt", {}),
            ),
          ]),
        ],
      ),
    ])
  }

  return {
    bindListeners,
    unbindListeners,
    renderPill,
    renderPopover,
  }
}

/**
 * Classic StatusBar item ("fleet-status") for legacy shell compatibility.
 */
export function createStatusBarItem(store) {
  return defineComponent({
    name: "KohakuFleetStatusBarItem",
    setup() {
      const ui = createQuickPopoverState(store)
      onMounted(() => ui.bindListeners())
      onBeforeUnmount(() => ui.unbindListeners())
      return () => h("span", { class: "kfl-status-wrap" }, [ui.renderPill(""), ui.renderPopover()])
    },
  })
}

/**
 * v2 Shell floating dock overlay ("stage") safely injecting the Fleet quick-switch pill
 * into [data-test="v2-dock"] > .kt-v2-float without disturbing Vue v-if anchors.
 */
export function createDockStageOverlay(store) {
  return defineComponent({
    name: "KohakuFleetDockStageOverlay",
    setup() {
      const ui = createQuickPopoverState(store)
      const dockSlotEl = ref(null)
      let ownSlotEl = null
      let observer = null
      let observedPillBar = null
      let observedChain = []
      let observingBody = false
      let rafId = null

      function removeDockSlot() {
        const target = ownSlotEl || dockSlotEl.value
        ownSlotEl = null
        dockSlotEl.value = null
        if (target && target.parentNode) {
          target.parentNode.removeChild(target)
        }
      }

      function configureNarrowObserver(pillBar) {
        if (!observer || typeof document === "undefined") return
        if (!pillBar) {
          if (!observingBody && document.body) {
            observer.disconnect()
            observer.observe(document.body, { childList: true, subtree: true })
            observingBody = true
            observedPillBar = null
            observedChain = []
          }
          return
        }
        const chain = []
        let cur = pillBar
        while (cur) {
          chain.push(cur)
          if (cur === document.body) break
          cur = cur.parentNode
        }
        if (
          !observingBody &&
          observedPillBar === pillBar &&
          chain.length === observedChain.length &&
          chain.every((node, idx) => node === observedChain[idx])
        ) {
          return
        }
        observer.disconnect()
        for (const node of chain) {
          if (node === document.body) {
            observer.observe(node, { childList: true, subtree: false })
          } else {
            observer.observe(node, {
              childList: true,
              subtree: false,
              attributes: true,
              attributeFilter: ["style", "class", "hidden", "aria-hidden"],
            })
          }
        }
        observedPillBar = pillBar
        observedChain = chain
        observingBody = false
      }

      function syncDockMount() {
        if (typeof document === "undefined") return
        const pillBar = findVisibleDockPillBar(document)
        if (!pillBar) {
          if (ownSlotEl && ownSlotEl.isConnected === false) {
            dockSlotEl.value = null
          }
          configureNarrowObserver(null)
          return
        }
        if (ownSlotEl && ownSlotEl.parentNode === pillBar) {
          if (dockSlotEl.value !== ownSlotEl) {
            dockSlotEl.value = ownSlotEl
          }
          configureNarrowObserver(pillBar)
          return
        }
        if (!ownSlotEl) {
          ownSlotEl = document.createElement("span")
          ownSlotEl.className = "kfl-dock-slot"
          ownSlotEl.setAttribute("data-test", DOCK_SLOT_ATTR)
        }
        if (ownSlotEl.parentNode && ownSlotEl.parentNode !== pillBar) {
          ownSlotEl.parentNode.removeChild(ownSlotEl)
        }
        if (pillBar.firstChild) {
          pillBar.insertBefore(ownSlotEl, pillBar.firstChild)
        } else {
          pillBar.appendChild(ownSlotEl)
        }
        dockSlotEl.value = ownSlotEl
        configureNarrowObserver(pillBar)
      }

      function scheduleSync() {
        if (rafId !== null) return
        if (typeof window !== "undefined" && typeof window.requestAnimationFrame === "function") {
          rafId = window.requestAnimationFrame(() => {
            rafId = null
            syncDockMount()
          })
        } else {
          syncDockMount()
        }
      }

      onMounted(() => {
        ui.bindListeners()
        if (typeof MutationObserver !== "undefined") {
          observer = new MutationObserver(() => {
            const visibleBar = typeof document !== "undefined" ? findVisibleDockPillBar(document) : null
            if (
              ownSlotEl &&
              ownSlotEl.isConnected !== false &&
              observedPillBar &&
              ownSlotEl.parentNode === observedPillBar &&
              visibleBar === observedPillBar &&
              isElementVisible(observedPillBar)
            ) {
              return
            }
            scheduleSync()
          })
        }
        syncDockMount()
      })

      onBeforeUnmount(() => {
        if (rafId !== null && typeof window !== "undefined" && typeof window.cancelAnimationFrame === "function") {
          window.cancelAnimationFrame(rafId)
          rafId = null
        }
        if (observer) {
          observer.disconnect()
          observer = null
        }
        observedPillBar = null
        observedChain = []
        observingBody = false
        ui.unbindListeners()
        removeDockSlot()
      })

      return () =>
        h("span", { class: "kfl-stage-anchor", "aria-hidden": "true" }, [
          dockSlotEl.value
            ? h(Teleport, { to: dockSlotEl.value }, [ui.renderPill("kfl-status-pill--dock")])
            : null,
          ui.renderPopover(),
        ])
    },
  })
}
