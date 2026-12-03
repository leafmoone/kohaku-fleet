from __future__ import annotations

import asyncio
from typing import Annotated, TypeAlias

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.routing import APIRoute
from kohakuterrarium.api.auth.models import User
from kohakuterrarium.api.ext import caller_is_admin, get_auth_config, require_user
from pydantic import BaseModel, ConfigDict, Field, SecretStr

from .colab_manager import Acquire, Adopt, Body, Exec, Release, colab_state, manager
from .models import FleetError, Scope, alias_name, scope_for, secret_value
from .ssh_manager import parse_ssh_command
from .ui_owner import (
    bootstrap_action,
    import_action,
    invalidate_state_cache,
    probe_action,
    sync_action,
)


class _PrivateErrors(APIRoute):
    def get_route_handler(self):
        handler = super().get_route_handler()

        async def safe_handler(request: Request):
            try:
                return await handler(request)
            except RequestValidationError:
                raise HTTPException(422, "Invalid Fleet request") from None
            except FleetError as exc:
                raise HTTPException(exc.status, str(exc)) from None
            except OSError:
                raise HTTPException(502, "Could not access the SSH resource") from None

        return safe_handler


router = APIRouter(route_class=_PrivateErrors)


def _scope(
    request: Request, user: Annotated[User | None, Depends(require_user)]
) -> Scope:
    config = get_auth_config(request)
    scope = scope_for(
        user.id if user is not None else None,
        caller_is_admin(request, user),
        config.multi_user_enabled,
    )
    _ = scope.key
    return scope


Caller: TypeAlias = Annotated[Scope, Depends(_scope)]


class _Body(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)


class _Parse(_Body):
    raw: Annotated[str, Field(max_length=4096)]


class _Import(_Body):
    dry_run: bool
    selected_aliases: Annotated[list[str], Field(max_length=500)] | None = None


class _Node(_Body):
    alias: Annotated[str, Field(max_length=63)]


class _Bootstrap(_Node):
    password: SecretStr | None = None
    pubkey_path: Annotated[str, Field(max_length=4096)] | None = None
    sync_env_file: bool = False


@router.post("/parse-ssh")
def parse(body: _Parse, scope: Caller) -> dict:
    return parse_ssh_command(body.raw)


@router.post("/import-ssh-config")
def import_config(body: _Import, scope: Caller) -> dict:
    scope.require_ssh()
    aliases = [alias_name(alias) for alias in body.selected_aliases or ()]
    return import_action(scope, body.dry_run, aliases)


@router.post("/probe-node")
def probe(body: _Node, scope: Caller) -> dict:
    return probe_action(scope, body.alias)


@router.post("/bootstrap-node")
def bootstrap(body: _Bootstrap, scope: Caller) -> dict:
    scope.require_ssh()
    password = secret_value(
        body.password.get_secret_value() if body.password else "", "SSH password"
    )
    try:
        return bootstrap_action(
            scope, body.alias, password, body.pubkey_path or "", body.sync_env_file
        )
    finally:
        del password


@router.post("/sync-remote-env")
def sync(body: _Node, scope: Caller) -> dict:
    return sync_action(scope, body.alias)


@router.get("/colab/state")
def colab_snapshot(scope: Caller) -> dict:
    return colab_state(scope)


def _colab_empty(route: str, action: str) -> None:
    async def endpoint(scope: Caller, body: Body | None = None) -> dict:
        result = await manager(scope).action(
            action, body.model_dump() if body else {}, False
        )
        await asyncio.to_thread(invalidate_state_cache, scope)
        return result

    router.add_api_route(
        "/colab/" + route, endpoint, methods=["POST"], name="colab_" + action
    )


for _route, _action in (
    ("login/open", "open_login"),
    ("login/finish", "finish_login"),
    ("login/cancel", "cancel_login"),
    ("login/forget", "forget_login"),
    ("status/refresh", "refresh_status"),
):
    _colab_empty(_route, _action)


@router.post("/colab/leases/acquire")
async def colab_acquire(body: Acquire, scope: Caller) -> dict:
    await manager(scope).action("acquire", body.model_dump(), False)
    await asyncio.to_thread(invalidate_state_cache, scope)
    return await asyncio.to_thread(colab_state, scope)


@router.post("/colab/leases/adopt")
async def colab_adopt(body: Adopt, scope: Caller) -> dict:
    await manager(scope).action("adopt", body.model_dump(), False)
    await asyncio.to_thread(invalidate_state_cache, scope)
    return await asyncio.to_thread(colab_state, scope)


@router.post("/colab/leases/release")
async def colab_release(body: Release, scope: Caller) -> dict:
    result = await manager(scope).action("release", body.model_dump(), False)
    await asyncio.to_thread(invalidate_state_cache, scope)
    return result


@router.post("/colab/leases/exec")
async def colab_exec(body: Exec, scope: Caller) -> dict:
    return await manager(scope).action("exec", body.model_dump(), False)
