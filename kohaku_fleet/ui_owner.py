from __future__ import annotations

import asyncio
import logging
from concurrent.futures import Future
from copy import deepcopy
from dataclasses import asdict, replace
from pathlib import Path

from kohakuterrarium.api.ext import UICallContext
from kohakuterrarium.modules.ui_owner import (
    OwnerArgumentError,
    OwnerForbiddenError,
    UIOwnerMixin,
)

from . import ssh_manager as ssh
from .colab_manager import Snapshot, colab_state, manager
from .models import (
    Credential,
    Fleet,
    FleetError,
    Node,
    Scope,
    alias_name,
    credential_record,
    env_name,
    flag,
    identity_path,
    node_record,
    now,
    scope_for,
    secret_value,
    unique_names,
)
from .plugin import clear_prompt_cache, prompt_content
from .runtime_env import refresh_environment, refresh_vault_environment
from .vault import (
    LOCK,
    Vault,
    combined_secrets,
    credential_state,
    environment,
    load_fleet,
    redact,
    save_fleet,
)

LOG = logging.getLogger(__name__)
_STATE_CACHE: dict[tuple[str, bool, bool, Path, Path], Future[dict]] = {}
_CREDENTIAL_FIELDS = ("label", "aliases", "enabled_local", "forward_to_ssh")
_NODE_FIELDS = (
    "host",
    "port",
    "user",
    "identity_file",
    "proxy_jump",
    "workdir",
    "gpu_label",
    "note",
    "active",
    "is_primary",
)


def _scope(context: UICallContext | None) -> Scope:
    if context is None:
        return scope_for(None, False, None)
    return scope_for(context.user_id, context.is_admin, context.multi_user)


def _masked_nodes(
    nodes: tuple[Node, ...], values: dict[str, str], node_passwords: dict[str, str]
) -> list[dict]:
    return [
        {
            key: redact(value, values) if isinstance(value, str) else value
            for key, value in asdict(node).items()
        }
        | {
            "password_auth": bool(node.password_auth and has_pw),
            "has_saved_password": has_pw,
        }
        for node in nodes
        for has_pw in (bool(node_passwords.get(node.alias)),)
    ]


def state_for(scope: Scope, fleet: Fleet, vault: Vault) -> dict:
    values = vault.values(fleet)
    node_passwords = vault.node_passwords(fleet)
    secrets = combined_secrets(values, node_passwords)
    creds = credential_state(fleet, values)
    for credential in creds:
        credential["label"] = redact(credential["label"], secrets)
    return {
        "storage_backend": vault.backend,
        "pin_prompt_per_session": fleet.pin_prompt_per_session,
        "ssh_pubkeys": ssh.list_ssh_pubkeys(scope) if scope.may_use_ssh else [],
        "credentials": creds,
        "nodes": _masked_nodes(fleet.nodes, secrets, node_passwords),
        "overview": {
            "active_node_count": sum(node.active for node in fleet.nodes),
            "total_node_count": len(fleet.nodes),
            "primary_alias": redact(
                next((node.alias for node in fleet.nodes if node.is_primary), ""),
                secrets,
            ),
            "active_cred_count": sum(
                bool(values.get(cred.env_name))
                and (cred.enabled_local or cred.forward_to_ssh)
                for cred in fleet.credentials
            ),
            "prompt_preview": prompt_content(fleet, secrets, not scope.multi_user),
        },
    }


def invalidate_state_cache(scope: Scope | None) -> None:
    with LOCK:
        if scope is None:
            _STATE_CACHE.clear()
        else:
            # A write also invalidates a different permission view of the same fleet.
            for key in tuple(_STATE_CACHE):
                if key[0] == scope.key and key[3] == scope.config_root:
                    del _STATE_CACHE[key]


def _cached_state(scope: Scope) -> dict:
    key = (
        scope.key,
        scope.may_use_ssh,
        scope.multi_user,
        scope.config_root,
        scope.home,
    )
    while True:
        with LOCK:
            entry = _STATE_CACHE.get(key)
            build = entry is None
            if entry is None:
                entry = Future()
                if len(_STATE_CACHE) >= 128:
                    del _STATE_CACHE[next(iter(_STATE_CACHE))]
                _STATE_CACHE[key] = entry
        if build:
            try:
                entry.set_result(state_for(scope, load_fleet(scope), Vault(scope)))
            except Exception as exc:
                with LOCK:
                    if _STATE_CACHE.get(key) is entry:
                        del _STATE_CACHE[key]
                entry.set_exception(exc)
                raise
        snapshot = entry.result()
        with LOCK:
            if _STATE_CACHE.get(key) is entry:
                break
    # Lease state and quota freshness can change independently from Fleet metadata.
    return {**deepcopy(snapshot), "colab": colab_state(scope)}


def _update_record(entries: tuple, row: Credential | Node, name: str) -> tuple:
    lookup = getattr(row, name)
    if any(getattr(entry, name) == lookup for entry in entries):
        return tuple(
            row if getattr(entry, name) == lookup else entry for entry in entries
        )
    return (*entries, row)


def _set_node(fleet: Fleet, node: Node) -> Fleet:
    entries = _update_record(fleet.nodes, node, "alias")
    if node.is_primary:
        entries = tuple(
            replace(entry, is_primary=False)
            if entry.alias != node.alias and entry.is_primary
            else entry
            for entry in entries
        )
    return replace(fleet, nodes=entries)


def _scope_transition(scope: Scope, before: Fleet, after: Fleet) -> None:
    changed = {node.alias: node for node in after.nodes}
    for old in before.nodes:
        new = changed.get(old.alias)
        if new is None or (old.host, old.port) != (new.host, new.port):
            ssh.clear_managed_fingerprint(scope, old)
    ssh.sync_config(scope, after)
    save_fleet(scope, after)


def _credential_action(
    scope: Scope, fleet: Fleet, vault: Vault, action: str, payload: dict
) -> Fleet:
    if action == "upsert_credential":
        name = env_name(payload.get("env_name"))
        old = next(
            (entry for entry in fleet.credentials if entry.env_name == name),
            Credential(name),
        )
        credential = credential_record(
            asdict(old)
            | {key: payload[key] for key in _CREDENTIAL_FIELDS if key in payload}
            | {"updated_at": now()}
        )
        updated = replace(
            fleet, credentials=_update_record(fleet.credentials, credential, "env_name")
        )
        unique_names(updated.credentials)
        if "secret_value" in payload:
            value = secret_value(payload["secret_value"], "credential value")
            if value:
                vault.set(name, value)
    elif action == "toggle_credential":
        old = fleet.credential(env_name(payload.get("env_name")))
        credential = credential_record(
            asdict(old)
            | {
                key: payload[key]
                for key in ("enabled_local", "forward_to_ssh")
                if key in payload
            }
            | {"updated_at": now()}
        )
        updated = replace(
            fleet, credentials=_update_record(fleet.credentials, credential, "env_name")
        )
    else:
        old = fleet.credential(env_name(payload.get("env_name")))
        vault.set(old.env_name, "")
        updated = replace(
            fleet,
            credentials=tuple(entry for entry in fleet.credentials if entry != old),
        )
    save_fleet(scope, updated)
    refresh_vault_environment(scope, updated, vault)
    return updated


def _node_action(
    scope: Scope, fleet: Fleet, vault: Vault, action: str, payload: dict
) -> Fleet:
    scope.require_ssh()
    alias = alias_name(payload.get("alias"))
    password = (
        secret_value(payload.get("ssh_password", ""), "SSH password")
        if action == "upsert_node"
        else ""
    )
    clear = (
        flag(payload.get("clear_ssh_password", False), "clear_ssh_password")
        if action == "upsert_node"
        else False
    )
    if password and ("\r" in password or "\n" in password):
        raise FleetError(
            "SSH passwords stored for non-interactive use must be single-line"
        )
    if action == "delete_node":
        old = fleet.node(alias)
        clear = True
        updated = replace(
            fleet, nodes=tuple(node for node in fleet.nodes if node != old)
        )
    else:
        if action == "upsert_node":
            old = next((node for node in fleet.nodes if node.alias == alias), None)
            fields = {key: payload[key] for key in _NODE_FIELDS if key in payload}
        else:
            old = fleet.node(alias)
            allowed = (
                ("workdir", "note")
                if action == "quick_swap_node"
                else ("active", "is_primary")
            )
            fields = {key: payload[key] for key in allowed if key in payload}
        raw = payload.get("raw_ssh_cmd")
        if action == "quick_swap_node" or (action == "upsert_node" and raw):
            if not isinstance(raw, str):
                raise FleetError("Expected an SSH command")
            parsed = ssh.parse_ssh_command(raw)
            if not parsed["identity_file"]:
                parsed["identity_file"] = fields.get(
                    "identity_file", old.identity_file if old else ""
                )
            fields |= parsed
        node = node_record((asdict(old) if old else {"alias": alias}) | fields)
        if old is not None and (old.host, old.port, old.user) != (
            node.host,
            node.port,
            node.user,
        ):
            clear = True
            node = replace(
                node, last_status="", last_gpu_summary="", last_checked_at=""
            )
        if password or clear:
            node = replace(node, password_auth=bool(password))
        updated = _set_node(fleet, node)
    if clear:
        vault.set_node_password(alias, "")
    _scope_transition(scope, fleet, updated)
    if password:
        vault.set_node_password(alias, password)
    if password or clear:
        clear_prompt_cache(scope.key)
    refresh_vault_environment(scope, updated, vault)
    return updated


def apply_action(scope: Scope, action: str, payload: dict) -> dict:
    if not isinstance(payload, dict):
        raise FleetError("Expected a Fleet action object")
    with LOCK:
        invalidate_state_cache(scope)
        fleet = load_fleet(scope)
        vault = Vault(scope)
        if action in ("upsert_credential", "toggle_credential", "delete_credential"):
            fleet = _credential_action(scope, fleet, vault, action, payload)
        elif action in ("upsert_node", "quick_swap_node", "toggle_node", "delete_node"):
            fleet = _node_action(scope, fleet, vault, action, payload)
        elif action == "save_preferences":
            fleet = replace(
                fleet,
                pin_prompt_per_session=flag(
                    payload.get("pin_prompt_per_session"), "pin_prompt_per_session"
                ),
            )
            save_fleet(scope, fleet)
            if not fleet.pin_prompt_per_session:
                clear_prompt_cache(scope.key)
        elif action == "refresh_prompt_cache":
            clear_prompt_cache(scope.key)
        else:
            raise FleetError("Unknown Fleet action")
    return _cached_state(scope)


def import_action(
    scope: Scope, dry_run: bool, selected_aliases: list[str] | None
) -> dict:
    scope.require_ssh()
    with LOCK:
        fleet = load_fleet(scope)
        candidates = ssh.import_ssh_config(scope, fleet)
        vault = Vault(scope)
        imported = 0
        if not dry_run:
            selected = set(selected_aliases or ())
            items = tuple(node for node in candidates if node.alias in selected)
            if items:
                invalidate_state_cache(scope)
                updated = replace(fleet, nodes=(*fleet.nodes, *items))
                _scope_transition(scope, fleet, updated)
                fleet = updated
                imported = len(items)
        masked = _masked_nodes(
            candidates,
            vault.redaction_secrets(fleet),
            vault.node_passwords(replace(fleet, nodes=candidates)),
        )
    return {"candidates": masked, "imported": imported, "state": _cached_state(scope)}


def _probe_update(
    fleet: Fleet, node: Node, probe: ssh.Probe, values: dict[str, str]
) -> Fleet:
    return _set_node(
        fleet,
        replace(
            node,
            gpu_label=node.gpu_label or redact(probe.gpu_label, values),
            last_gpu_summary=redact(probe.gpu_summary, values),
            last_status=probe.status,
            last_checked_at=now(),
        ),
    )


def probe_action(scope: Scope, alias: str) -> dict:
    scope.require_ssh()
    with LOCK:
        fleet = load_fleet(scope)
        node = fleet.node(alias)
    probe = ssh.probe_node(scope, fleet, node)
    with LOCK:
        fleet = load_fleet(scope)
        current = fleet.node(alias)
        vault = Vault(scope)
        values = vault.redaction_secrets(fleet)
        if (
            current.host == node.host
            and current.port == node.port
            and current.user == node.user
        ):
            invalidate_state_cache(scope)
            fleet = _probe_update(fleet, current, probe, values)
            save_fleet(scope, fleet)
    return {
        "ok": probe.status == "online",
        "status": probe.status,
        "gpu_summary": redact(probe.gpu_summary, values),
        "detail": redact(probe.detail, values),
        "state": _cached_state(scope),
    }


def bootstrap_action(
    scope: Scope, alias: str, password: str, path: str, sync: bool
) -> dict:
    scope.require_ssh()
    with LOCK:
        fleet = load_fleet(scope)
        node = fleet.node(alias)
        vault = Vault(scope)
        values = vault.values(fleet)
        initial_secrets = combined_secrets(values, vault.node_passwords(fleet))
    result = ssh.bootstrap_node(
        scope, fleet, node, password, path, sync, environment(fleet, values, True)
    )

    def reload_target(expected: Node) -> tuple[Fleet, Node]:
        latest = load_fleet(scope)
        current = latest.node(alias)
        if (
            expected.host,
            expected.port,
            expected.user,
            expected.proxy_jump,
            expected.identity_file,
            expected.password_auth,
        ) != (
            current.host,
            current.port,
            current.user,
            current.proxy_jump,
            current.identity_file,
            current.password_auth,
        ):
            raise FleetError(
                "Node changed during setup; review its connection before retrying", 409
            )
        return latest, current

    with LOCK:
        fleet, current = reload_target(node)
        invalidate_state_cache(scope)
        if result.key_authorized:
            current = replace(current, identity_file=identity_path(result.identity))
            updated = _set_node(fleet, current)
            _scope_transition(scope, fleet, updated)
            fleet = updated
    probe = ssh.probe_node(scope, fleet, current, allow_password=False)
    with LOCK:
        fleet, current = reload_target(current)
        invalidate_state_cache(scope)
        auth_mode = "unverified"
        password_saved = False
        if probe.status == "online":
            auth_mode = "key"
            if current.password_auth or vault.has_node_password(alias):
                clear_prompt_cache(scope.key)
                vault.set_node_password(alias, "")
                current = replace(current, password_auth=False)
                updated = _set_node(fleet, current)
                _scope_transition(scope, fleet, updated)
                fleet = updated
        elif probe.status == "auth_needed" and password and not scope.multi_user:
            vault.set_node_password(alias, password)
            current = replace(current, password_auth=True)
            updated = _set_node(fleet, current)
            _scope_transition(scope, fleet, updated)
            fleet = updated
            clear_prompt_cache(scope.key)
            refresh_vault_environment(scope, fleet, vault)
            auth_mode = "password_vault"
            password_saved = True
    if password_saved:
        probe = ssh.probe_node(scope, fleet, current, allow_password=True)
    with LOCK:
        fleet, current = reload_target(current)
        invalidate_state_cache(scope)
        refresh_vault_environment(scope, fleet, vault)
        secrets = (
            vault.redaction_secrets(fleet)
            | {f"initial:{name}": value for name, value in initial_secrets.items()}
            | {"SSH password": password}
        )
        fleet = _probe_update(fleet, current, probe, secrets)
        save_fleet(scope, fleet)
        detail = "; ".join(part for part in (probe.detail, result.detail) if part)
    return {
        "ok": probe.status == "online",
        "key_authorized": auth_mode == "key" and result.key_authorized,
        "env_synced": result.env_synced,
        "password_saved": password_saved,
        "auth_mode": auth_mode,
        "gpu_summary": redact(probe.gpu_summary, secrets),
        "detail": redact(detail, secrets),
        "state": _cached_state(scope),
    }


def sync_action(scope: Scope, alias: str) -> dict:
    scope.require_ssh()
    with LOCK:
        fleet = load_fleet(scope)
        node = fleet.node(alias)
        vault = Vault(scope)
        values = environment(fleet, vault.values(fleet), True)
        secrets = vault.redaction_secrets(fleet)
        password = vault.get_node_password(node.alias) if node.password_auth else ""
    variables = ssh.sync_remote_env(
        scope, fleet, node, values, password=password, secrets=secrets
    )
    return {
        "ok": True,
        "synced_vars": list(variables),
        "detail": "Remote environment file synchronized",
    }


class PackageUI(UIOwnerMixin):
    def __init__(self) -> None:
        self._started = False

    def _ready_scope(self, context: UICallContext | None) -> Scope:
        scope = _scope(context)
        # KT constructs the handler on the event loop; initialize on the first worker read instead.
        if self._started:
            return scope
        with LOCK:
            if not self._started and not (scope.multi_user and scope.user_id is None):
                try:
                    if scope.multi_user:
                        refresh_environment(scope, Fleet(), {})
                    else:
                        refresh_vault_environment(
                            scope, load_fleet(scope), Vault(scope)
                        )
                except (OSError, FleetError) as exc:
                    LOG.warning("Fleet runtime startup failed (%s)", type(exc).__name__)
                else:
                    self._started = True
        return scope

    @staticmethod
    def _empty_state() -> dict:
        return {
            "colab": Snapshot().public(False),
            "storage_backend": "file",
            "pin_prompt_per_session": True,
            "ssh_pubkeys": [],
            "credentials": [],
            "nodes": [],
            "overview": {
                "active_node_count": 0,
                "total_node_count": 0,
                "primary_alias": "",
                "active_cred_count": 0,
                "prompt_preview": "",
            },
        }

    def _read_state(self, context: UICallContext | None) -> dict:
        scope = self._ready_scope(context)
        if scope.multi_user and scope.user_id is None:
            return self._empty_state()
        return _cached_state(scope)

    async def ui_state(self, context: UICallContext | None = None) -> dict:
        if context and context.multi_user and context.user_id is None:
            return self._empty_state()
        return await asyncio.to_thread(self._read_state, context)

    async def aclose(self) -> None:
        await asyncio.to_thread(invalidate_state_cache, None)
        scope = await asyncio.to_thread(_scope, None)
        if not scope.multi_user:
            await manager(scope).aclose()

    async def _colab_call(self, scope: Scope, action: str, args: dict) -> dict:
        try:
            result = await manager(scope).action(action, args, False)
        except FleetError as exc:
            error = OwnerForbiddenError if exc.status == 403 else OwnerArgumentError
            raise error(str(exc)) from None
        state = await asyncio.to_thread(_cached_state, scope)
        self.ui_emit(
            "state", state, user_id=scope.user_id if scope.multi_user else None
        )
        return result if action == "exec" else state

    async def ui_call(
        self, action: str, args: dict, context: UICallContext | None = None
    ) -> dict:
        scope = await asyncio.to_thread(self._ready_scope, context)
        if action.startswith("colab_"):
            return await self._colab_call(scope, action.removeprefix("colab_"), args)
        try:
            state = await asyncio.to_thread(apply_action, scope, action, args)
        except FleetError as exc:
            error = OwnerForbiddenError if exc.status == 403 else OwnerArgumentError
            raise error(str(exc)) from None
        except OSError:
            raise OwnerArgumentError(
                "An SSH configuration file could not be updated"
            ) from None
        self.ui_emit(
            "state", state, user_id=scope.user_id if scope.multi_user else None
        )
        return state
