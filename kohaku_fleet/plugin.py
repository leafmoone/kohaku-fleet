from __future__ import annotations

import asyncio
import logging
from collections import OrderedDict
from collections.abc import Mapping
from threading import RLock

from kohakuterrarium.modules.plugin.base import BasePlugin, PluginContext
from kohakuterrarium.modules.tool.base import BaseTool

from .colab_manager import GPU_OPTIONS, colab_state
from .colab_tool import FleetColabTool
from .models import Fleet, FleetError, Scope, alias_name, scope_for
from .runtime_env import refresh_environment, refresh_vault_environment
from .ssh_tool import FleetSshTool
from .vault import Vault, load_fleet, redact

LOG = logging.getLogger(__name__)
_CACHE: OrderedDict[tuple[str, str], str] = OrderedDict()
_LOCK = RLock()
_DOCS = {
    "colab": (
        "Open Colab login in Fleet, sign in with the intended account in the dedicated system browser, close that window, then click Complete Login. Binding allows this single-user host agent to start billable GPU sessions. "
        "No OAuth client or additional spend configuration is required. Use status for balance, hourly rate and active lease IDs; null means unknown. "
        f"Acquire gpu={'|'.join(GPU_OPTIONS)} (G4: RTX PRO 6000), with optional high_mem=true and max_retries=0..5 (default 2). "
        "After backoff Fleet checks assignments first; 429/503 retries only when no runtime appeared, while 502/504 are lookup-only. "
        "To use a browser runtime, adopt its exact endpoint from status.external_runtimes (default alias colab-web). Exec uses its verified kernel. "
        "Use forward_credentials=true only for trusted code to include opted-in Fleet variables. "
        "Release by lease_id after saving outputs to terminate the runtime. For adopted leases only, detach_only=true forgets the binding without stopping the runtime or its billing."
    ),
    "ssh": (
        "Use `fleet_ssh` (`action='list'` to inspect current nodes in real time, or "
        "`action='exec'` with `alias` and `command` to run remote commands, optional "
        "`no_cd`, `forward_credentials`, `timeout_sec`; `action='fetch'` with `alias`, `remote_path` "
        "and optional workspace-relative `local_path` to save one file without overwriting), or run `ssh <alias>` / `scp` / "
        "`kt-ssh <alias> '<command>'` in a local shell."
    ),
    "credentials": "Use environment variable names without echoing their values. Only enabled local credentials are injected. Only explicitly opted-in credentials are forwarded. The remote host can read its own command environment; use trusted nodes.",
}


def clear_prompt_cache(scope_key: str) -> None:
    with _LOCK:
        for entry in tuple(_CACHE):
            if entry[0] == scope_key:
                del _CACHE[entry]


def prompt_content(fleet: Fleet, values: Mapping[str, str], host_access: bool) -> str:
    if not host_access:
        return ""
    active = [node for node in fleet.nodes if node.active]
    variables = sorted(
        {
            name
            for entry in fleet.credentials
            if values.get(entry.env_name)
            and (entry.enabled_local or entry.forward_to_ssh)
            for name in (entry.env_name, *entry.aliases)
        }
    )
    if not active and not variables:
        return ""
    lines = ["[Fleet & Credentials]"]
    if active:
        lines.append(
            'Active SSH hosts (use `fleet_ssh` tool, or `ssh <alias>` / `scp` / `kt-ssh <alias> "<cmd>"`):'
        )
        for node in active:
            details = ["PRIMARY"] if node.is_primary else []
            if node.gpu_label:
                details.append(redact(node.gpu_label, values))
            if node.workdir:
                details.append("workdir: " + redact(node.workdir, values)[:120])
            if node.note:
                details.append(redact(node.note, values)[:160])
            alias = redact(alias_name(node.alias), values)
            lines.append(f"- {alias}" + (f" ({', '.join(details)})" if details else ""))
    if variables:
        lines.append(
            "Available env credentials (NEVER echo or ask for values): "
            + ", ".join(variables)
            + "."
        )
    return "\n".join(lines)


class FleetPlugin(BasePlugin):
    name = "fleet"
    description = "SSH compute cluster & GPU/DCU node manager with live telemetry"
    doc_prefix = "fleet"

    def __init__(self) -> None:
        super().__init__()
        self._scope: Scope | None = None
        self._last_summary = ""

    def on_disable(self) -> None:
        self._scope = None
        self._last_summary = ""

    def contribute_tools(self) -> list[BaseTool]:
        return [FleetSshTool(), FleetColabTool()]

    def doc_topics(self, context: PluginContext | None) -> list[str]:
        return list(_DOCS)

    def doc_topic(self, topic: str, context: PluginContext | None) -> str | None:
        return _DOCS.get(topic)

    async def on_load(self, context: PluginContext) -> None:
        self._scope = await asyncio.to_thread(scope_for, None, False, None)
        await asyncio.to_thread(self._initialize, self._scope)

    def _initialize(self, scope: Scope) -> None:
        try:
            if scope.multi_user:
                refresh_environment(scope, Fleet(), {})
                return
            fleet = load_fleet(scope)
            refresh_vault_environment(scope, fleet, Vault(scope))
        except FleetError as exc:
            LOG.warning("Fleet runtime initialization failed (status %s)", exc.status)

    def get_prompt_content(self, context: PluginContext) -> str | None:
        try:
            scope = self._scope or scope_for(None, False, None)
            if scope.multi_user:
                return None
            key = (scope.key, context.session_id)
            with _LOCK:
                if key in _CACHE:
                    self._last_summary = _CACHE[key]
                    return self._last_summary or None
            fleet = load_fleet(scope)
            self._last_summary = prompt_content(
                fleet, Vault(scope).redaction_secrets(fleet), True
            )
            pool = colab_state(scope)
            if pool["auth_state"] == "authenticated" or any(
                lease["state"] != "released" for lease in pool["leases"]
            ):
                self._last_summary = (
                    self._last_summary
                    + "\nColab GPU pool: use fleet_colab status (info: fleet:colab)."
                ).strip()
            if fleet.pin_prompt_per_session and context.session_id:
                with _LOCK:
                    if key not in _CACHE and len(_CACHE) >= 512:
                        _CACHE.popitem(last=False)
                    self._last_summary = _CACHE.setdefault(key, self._last_summary)
            return self._last_summary or None
        except FleetError as exc:
            LOG.warning("Could not render Fleet prompt (status %s)", exc.status)
            return None
