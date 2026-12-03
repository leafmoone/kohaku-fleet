"""Browser-owned, scope-isolated GPU leases. State reads have no network side effects."""

from __future__ import annotations

import asyncio
import math
import random
import re
from datetime import UTC, datetime, timedelta
from pathlib import Path
from threading import Lock
from typing import Annotated, Literal
from uuid import UUID, uuid4

from filelock import FileLock, Timeout
from kohakuterrarium.browser.errors import BrowserLaunchError, BrowserUnavailableError
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from .colab_auth import CLOSE_LOGIN, PROFILE_BUSY, ColabAuth
from .colab_browser import NativeLauncher
from .colab_provider import GPU_VERIFY, kernel_exec
from .models import FleetError, Scope, alias_name, now
from .vault import (
    Vault,
    atomic_write,
    ensure_private_dir,
    environment,
    load_fleet,
    read_object,
    redact,
)

EMPTY_LEASE_GRACE = timedelta(seconds=15)
GPU = Literal["T4", "L4", "A100", "G4", "H100"]
_GPU_VERIFY_PATTERNS = {
    gpu: re.compile(rf"\b{pattern}\b", re.IGNORECASE)
    for gpu, pattern in {
        "T4": "T4",
        "L4": "L4",
        "A100": "A100",
        "G4": r"(?:G4|RTX\s+PRO\s+6000)",
        "H100": "H100",
    }.items()
}
_ACCELERATOR = Annotated[str, Field(pattern=r"^[A-Za-z0-9 _.-]{1,48}$")]
_RUNTIME_LABEL = Annotated[str, Field(pattern=r"^[A-Za-z0-9 _.-]{0,48}$")]
LEASE_ID = Annotated[str, Field(pattern=r"^[a-f0-9]{32}$")]
ALIAS = Annotated[str, Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,62}$")]
ENDPOINT = Annotated[str, Field(pattern=r"^[a-zA-Z0-9_-]{1,160}$")]


class Body(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")


class Acquire(Body):
    gpu: GPU = "T4"
    alias: ALIAS = "colab"
    high_mem: bool = False
    max_retries: Annotated[int, Field(ge=0, le=5)] = 2


class ExternalRuntime(Body):
    model_config = ConfigDict(frozen=True)

    endpoint: ENDPOINT
    accelerator: _RUNTIME_LABEL = ""
    variant: _RUNTIME_LABEL = ""
    shape: _RUNTIME_LABEL = ""


class Adopt(Body):
    endpoint: ENDPOINT
    alias: ALIAS = "colab-web"


class Release(Body):
    lease_id: LEASE_ID
    detach_only: bool = False


class Exec(Body):
    lease_id: LEASE_ID | None = None
    alias: ALIAS | None = None
    command: Annotated[str, Field(min_length=1, max_length=32768)]
    forward_credentials: bool = False
    timeout_sec: Annotated[int, Field(ge=1, le=3600)] = 300


class Quota(Body):
    tier: Literal["unknown", "free", "pro", "pro_plus", "payg"] = "unknown"
    balance_cu: float | None = None
    burn_rate_cu_per_hour: float | None = None
    active_assignments: int | None = None
    estimated_hours_left: float | None = None
    source: Literal["browser_ccu", "v1beta", "none"] = "none"
    observed_at: str = ""
    stale: bool = True


class Lease(Body):
    lease_id: LEASE_ID
    alias: ALIAS
    requested_gpu: _ACCELERATOR = "T4"
    high_mem: bool = False
    adopted: bool = False
    actual_gpu: str = ""
    vram_total_mb: int | None = None
    state: Literal[
        "allocating",
        "verifying",
        "kernel_ready",
        "ready",
        "release_pending",
        "released",
        "failed",
    ] = "allocating"
    transport: Literal["kernel", "local_bridge"] = "kernel"
    ssh_ready: bool = False
    created_at: str = Field(default_factory=now)
    updated_at: str = Field(default_factory=now)
    last_error: str = ""
    subject: Annotated[str, Field(pattern=r"^[a-f0-9]{64}$")]
    endpoint: ENDPOINT | None = None
    excluded: list[ENDPOINT] = Field(default_factory=list)
    rejected: bool = False

    def public(self) -> dict:
        return self.model_dump(exclude={"subject", "endpoint", "excluded", "rejected"})

    @property
    def live(self) -> bool:
        return self.state != "released" and not self.rejected

    def reconciliation_delay(self) -> float:
        try:
            age = datetime.now(UTC) - datetime.fromisoformat(self.updated_at)
        except (TypeError, ValueError):
            # An old snapshot without a usable offset cannot establish elapsed time.
            return EMPTY_LEASE_GRACE.total_seconds()
        return max(0.0, (EMPTY_LEASE_GRACE - max(age, timedelta(0))).total_seconds())

    def mark_released(self) -> None:
        self.state = "released"
        self.last_error = ""
        self.updated_at = now()

    def claims(self, endpoint: str) -> bool:
        return self.endpoint == endpoint or (
            self.endpoint is None and endpoint not in self.excluded
        )

    def params(self) -> dict:
        return {
            "expected": self.subject,
            "endpoint": self.endpoint,
            "excluded": self.excluded,
            "nbh": str(UUID(self.lease_id)).replace("-", "_").ljust(44, "."),
            "gpu": self.requested_gpu,
            "high_mem": self.high_mem,
            "adopted": self.adopted,
        }


class Snapshot(Body):
    auth_state: Literal["unauthenticated", "logging_in", "authenticated", "error"] = (
        "unauthenticated"
    )
    before_login: Literal["unauthenticated", "authenticated", "error"] = (
        "unauthenticated"
    )
    subject: str = ""
    browser_executable: str = ""
    browser_target: str = ""
    launcher: NativeLauncher | None = None
    login_id: str = ""
    user: Annotated[str, Field(pattern=r"^[0-9]{1,3}$")] = "0"
    account_hint: str = ""
    last_error: str = ""
    quota: Quota = Field(default_factory=Quota)
    leases: list[Lease] = Field(default_factory=list)
    external_runtimes: list[ExternalRuntime] = Field(default_factory=list)

    def public(self, enabled: bool) -> dict:
        live = [lease for lease in self.leases if lease.live]
        result = self.model_dump(
            exclude={
                "leases",
                "external_runtimes",
                "subject",
                "before_login",
                "user",
                "browser_executable",
                "browser_target",
                "launcher",
                "login_id",
            }
        ) | {
            "enabled": enabled,
            "leases": [l.public() for l in self.leases],
            "external_runtimes": [
                r.model_dump()
                for r in self.external_runtimes
                if enabled
                and self.auth_state == "authenticated"
                and not any(lease.claims(r.endpoint) for lease in live)
            ],
        }
        if (
            self.quota.observed_at
            and (
                datetime.now(UTC) - datetime.fromisoformat(self.quota.observed_at)
            ).total_seconds()
            > 90
        ):
            result["quota"]["stale"] = True
        return result


def quota_from(raw: dict, tier: str) -> Quota:
    def number(k: str) -> float | None:
        n = raw.get(k)
        if n is None:
            return None
        if (
            isinstance(n, bool)
            or not isinstance(n, (int, float))
            or not math.isfinite(n)
            or n < 0
        ):
            raise FleetError("Invalid Colab quota response", 502)
        return float(n)

    balance = number("currentBalance")
    rate = number("consumptionRateHourly")
    count = number("assignmentsCount")
    if count is not None and not count.is_integer():
        raise FleetError("Invalid Colab assignment count", 502)
    tier = tier.lower().replace("subscription_tier_", "").replace(" ", "_")
    return Quota.model_validate(
        {
            "tier": tier if tier in ("free", "pro", "pro_plus", "payg") else "unknown",
            "balance_cu": balance,
            "burn_rate_cu_per_hour": rate,
            "active_assignments": None if count is None else int(count),
            "estimated_hours_left": balance / rate
            if rate and balance is not None
            else None,
            "source": "browser_ccu",
            "observed_at": now(),
            "stale": False,
        }
    )


def _external_runtime(raw: object) -> ExternalRuntime:
    try:
        return ExternalRuntime.model_validate(raw)
    except ValidationError:
        raise FleetError("Invalid Colab assignment metadata", 502) from None


def _retry_delay(attempt: int) -> float:
    return min(30.0, 2.0 * 2**attempt) + random.uniform(0.2, 1.2)


class ColabManager:
    def __init__(self, scope: Scope) -> None:
        self.scope = scope
        self.path = scope.root / "colab_state.json"
        self.auth = ColabAuth(scope)

    def load(self) -> Snapshot:
        try:
            return Snapshot.model_validate(read_object(self.path))
        except ValidationError:
            raise FleetError("Invalid Fleet Colab state file", 500) from None

    def save(self, s: Snapshot) -> None:
        atomic_write(self.path, s.model_dump_json(indent=2).encode(), 0o600)

    def state(self) -> dict:
        if self.scope.multi_user:
            return Snapshot().public(False)
        return self.load().public(True)

    def target(self, s: Snapshot, lid: str | None, alias: str | None) -> Lease:
        if bool(alias) == bool(lid):
            raise FleetError("Specify exactly one lease_id or alias")
        for lease in s.leases:
            if lease.lease_id == lid or (lease.alias == alias and lease.live):
                if s.subject != lease.subject:
                    raise FleetError("Lease belongs to a different Google account", 403)
                return lease
        raise FleetError("Unknown lease in this Fleet scope", 404)

    def _available_alias(self, s: Snapshot, alias: str) -> None:
        if any(
            n.alias.casefold() == alias.casefold() for n in load_fleet(self.scope).nodes
        ):
            raise FleetError("Alias already belongs to a Fleet node", 409)
        if any(l.live and l.alias.casefold() == alias.casefold() for l in s.leases):
            raise FleetError("Alias already belongs to a Colab lease", 409)

    def _remember(self, s: Snapshot, lease: Lease) -> None:
        # History pruning must never discard a handle to a possibly billable runtime.
        s.leases = [
            old for i, old in enumerate(s.leases) if old.live or i >= len(s.leases) - 30
        ] + [lease]
        s.quota.stale = True
        self.save(s)

    async def adopt(self, s: Snapshot, req: Adopt) -> dict:
        if s.auth_state != "authenticated" or not s.subject:
            raise FleetError("Finish binding the Colab browser profile first", 403)
        alias = alias_name(req.alias)
        self._available_alias(s, alias)
        for old in s.leases:
            if old.live and old.claims(req.endpoint):
                raise FleetError(
                    "Runtime already bound or allocation unresolved; refresh first", 409
                )
        raw = await self.auth.call(
            "adopt", {"expected": s.subject, "endpoint": req.endpoint}
        )
        runtime = _external_runtime(raw)
        if runtime.endpoint != req.endpoint:
            raise FleetError(
                "Colab assignment identity changed; refusing to adopt it", 409
            )
        lease = Lease(
            lease_id=uuid4().hex,
            subject=s.subject,
            alias=alias,
            adopted=True,
            endpoint=runtime.endpoint,
            requested_gpu=runtime.accelerator or "ADOPTED",
            high_mem=runtime.shape.lower() == "hm",
        )
        # Keep the last confirmed summary so a local detach can expose it without a provider call.
        s.external_runtimes = [
            r for r in s.external_runtimes if r.endpoint != req.endpoint
        ] + [runtime]
        self._remember(s, lease)
        await self.verify(s, lease)
        return lease.public()

    async def refresh(self, s: Snapshot, binding: bool) -> None:
        if not binding and not s.subject:
            raise FleetError("Bind Colab using the Fleet login window first", 401)
        row = await self.auth.call("status", {"expected": "" if binding else s.subject})
        tag = row.get("tag")
        if not isinstance(tag, str) or not re.fullmatch(r"[a-f0-9]{64}", tag):
            raise FleetError(
                "Sign in and return to the Colab page before finishing", 401
            )
        if any(l.live and l.subject != tag for l in s.leases):
            raise FleetError(
                "Return to the Google account that owns the current lease", 403
            )
        s.quota = quota_from(row, str(row.get("tier", "unknown")))
        user = row.get("user")
        if not isinstance(user, str) or not re.fullmatch("[0-9]{1,3}", user):
            raise FleetError("Invalid Colab account selector", 502)
        rows = row.get("assignments")
        if not isinstance(rows, list):
            raise FleetError("Incomplete Colab assignment inventory", 502)
        s.external_runtimes = [_external_runtime(r) for r in rows]
        s.user = user
        s.subject = tag
        s.account_hint = "Colab · " + tag[:6]
        s.auth_state = "authenticated"
        for lease in s.leases:
            if not lease.live:
                continue
            # An empty lookup after a timeout is not confirmation that no allocation is pending.
            close_empty = (
                lease.state == "release_pending" and lease.reconciliation_delay() == 0
            )
            found = await self.reconcile(lease, close_empty=close_empty)
            if found and lease.state in ("allocating", "verifying", "failed"):
                await self.verify(s, lease)
            self.save(s)

    async def reconcile(self, lease: Lease, *, close_empty: bool) -> bool:
        lookup = await self.auth.call("lookup", lease.params())
        if "endpoint" not in lookup or type(lookup.get("unexpected")) is not bool:
            raise FleetError("Incomplete Colab assignment lookup; lease retained", 502)
        endpoint = lookup["endpoint"]
        if endpoint is None:
            if lookup.get("listed") is not False:
                raise FleetError(
                    "Colab inventory and notebook assignment disagree; lease retained",
                    409,
                )
            if lease.endpoint is None and lookup["unexpected"]:
                lease.last_error = "Colab lists a new runtime not linked to this notebook. Check your Colab sessions, then refresh; no runtime was released."
                raise FleetError(lease.last_error, 409)
            if lease.endpoint is not None or close_empty:
                lease.mark_released()
            return False
        if (
            not isinstance(endpoint, str)
            or not re.fullmatch(r"[A-Za-z0-9_-]{1,160}", endpoint)
            or endpoint in lease.excluded
            or (lease.endpoint and lease.endpoint != endpoint)
        ):
            raise FleetError(
                "Colab assignment identity changed; refusing to manage it", 409
            )
        lease.endpoint = endpoint
        return True

    async def run_job(
        self, lease: Lease, command: str, values: dict[str, str], timeout: int
    ) -> dict:
        info = await self.auth.call("connection", lease.params())
        return await kernel_exec(info, command, values, timeout)

    async def verify(self, s: Snapshot, lease: Lease) -> None:
        lease.state = "verifying"
        lease.updated_at = now()
        self.save(s)
        try:
            r = await self.run_job(lease, GPU_VERIFY, {}, 30)
            lines = r["stdout"].strip().splitlines() if r["ok"] else []
            match = (
                re.fullmatch(r"([A-Za-z0-9 ()_.-]{1,96}),\s*(\d{1,7})", lines[0])
                if lines
                else None
            )
            pattern = _GPU_VERIFY_PATTERNS.get(lease.requested_gpu)
            if (
                match
                and int(match[2]) > 0
                and (lease.adopted or (pattern and pattern.search(match[1])))
            ):
                lease.vram_total_mb = int(match[2])
                lease.actual_gpu = f"{match[1]} ({match[2]} MiB)"
            elif (
                lease.adopted
                and lease.requested_gpu.upper() in ("ADOPTED", "CPU", "NONE")
                and r.get("ok") is False
                and (
                    r.get("exit_code") in (100, 127)
                    or "no devices were found" in str(r.get("stderr", "")).lower()
                )
            ):
                # A completed shell job on a CPU runtime does not require nvidia-smi.
                lease.actual_gpu, lease.vram_total_mb = "CPU / No GPU", None
            else:
                raise FleetError(
                    "Requested GPU did not pass hardware verification", 409
                )
        except Exception as exc:  # noqa: BLE001 - Kernel transport errors may contain connection credentials.
            err = (
                exc
                if isinstance(exc, FleetError)
                else FleetError("Colab kernel verification interrupted", 502)
            )
            lease.state, lease.last_error = "failed", str(err)
            self.save(s)
            if not lease.adopted:
                await self.release(s, lease)
            raise err from None
        lease.state = "kernel_ready"
        lease.last_error = ""
        lease.updated_at = now()
        self.save(s)

    async def acquire(self, s: Snapshot, req: Acquire) -> dict:
        if s.auth_state != "authenticated" or not s.subject:
            raise FleetError("Finish binding the Colab browser profile first", 403)
        alias = alias_name(req.alias)
        lease = next((l for l in s.leases if l.live and not l.adopted), None)
        if lease:
            if (
                lease.subject != s.subject
                or lease.alias != alias
                or lease.requested_gpu != req.gpu
                or lease.high_mem != req.high_mem
                or lease.state == "release_pending"
            ):
                raise FleetError(
                    "An unresolved Colab lease already exists; refresh or release it first",
                    409,
                )
            if await self.reconcile(lease, close_empty=False):
                if lease.state != "kernel_ready":
                    await self.verify(s, lease)
                return lease.public()
            if lease.state == "released":
                self.save(s)
                raise FleetError(
                    "Previous runtime ended; request a new lease explicitly", 409
                )
            raise FleetError(
                "Prior allocation is not yet visible; refresh to reconcile. No new GPU was requested.",
                409,
            )
        else:
            self._available_alias(s, alias)
            lease = Lease(
                lease_id=uuid4().hex,
                alias=alias,
                requested_gpu=req.gpu,
                high_mem=req.high_mem,
                subject=s.subject,
            )
            row = await self.auth.call("prepare", lease.params())
            blocked = row.get("excluded")
            if not isinstance(blocked, list) or not all(
                isinstance(x, str) and re.fullmatch(r"[A-Za-z0-9_-]{1,160}", x)
                for x in blocked
            ):
                raise FleetError("Could not identify existing assignments", 502)
            lease.excluded = blocked
            self._remember(s, lease)
        # A notebook ID is a lookup key, not a documented POST idempotency token.
        failure: FleetError | None = None
        for attempt in range(req.max_retries + 1):
            if failure is not None:
                await asyncio.sleep(_retry_delay(attempt - 1))
                try:
                    if await self.reconcile(lease, close_empty=False):
                        break
                except FleetError as exc:
                    lease.last_error = str(exc)
                    self.save(s)
                    raise
                if failure.status not in (429, 503):
                    if attempt == req.max_retries:
                        raise failure
                    continue
            try:
                row = await self.auth.call("acquire", lease.params())
                if row.get("notSubmitted") is True:
                    lease.rejected = attempt == 0
                    raise FleetError(
                        "Inventory changed before submission. Refresh and review the lease.",
                        409,
                    )
                ep = row.get("endpoint")
                if (
                    not isinstance(ep, str)
                    or not re.fullmatch(r"[A-Za-z0-9_-]{1,160}", ep)
                    or ep in lease.excluded
                ):
                    raise FleetError("Unexpected Colab assignment", 409)
                lease.endpoint = ep
                break
            except FleetError as exc:
                lease.state, lease.last_error, lease.updated_at = (
                    "failed",
                    str(exc),
                    now(),
                )
                if exc.status == 412 and attempt == 0:
                    lease.rejected = True
                self.save(s)
                if (
                    lease.rejected
                    or exc.status not in (429, 502, 503, 504)
                    or attempt == req.max_retries
                ):
                    raise
                failure = exc
        await self.verify(s, lease)
        return lease.public()

    async def release(self, s: Snapshot, lease: Lease) -> None:
        if not lease.live:
            return
        s.quota.stale = True
        if lease.state != "release_pending":
            lease.state = "release_pending"
            if lease.endpoint is not None:
                lease.updated_at = now()
        self.save(s)
        delay = lease.reconciliation_delay() if lease.endpoint is None else 0.0
        found = await self.reconcile(lease, close_empty=delay == 0)
        if not found and delay:
            # A just-timed-out POST may still become visible. Recheck without ever reposting it.
            await asyncio.sleep(delay)
            found = await self.reconcile(lease, close_empty=True)
        if found:
            row = await self.auth.call("release", lease.params())
            if row.get("released") is not True or await self.reconcile(
                lease, close_empty=False
            ):
                raise FleetError(
                    "Release not confirmed; runtime may still be billed", 409
                )
        if lease.state == "released":
            s.external_runtimes = [
                r for r in s.external_runtimes if r.endpoint != lease.endpoint
            ]
        self.save(s)

    async def execute(self, s: Snapshot, req: Exec) -> dict:
        lease = self.target(s, req.lease_id, req.alias)
        if lease.state != "kernel_ready":
            raise FleetError("Colab kernel is not ready", 409)
        fleet = load_fleet(self.scope)
        vault = Vault(self.scope)
        values = (
            environment(fleet, vault.values(fleet), True)
            if req.forward_credentials
            else {}
        )
        if sum(len(k) + len(v) for k, v in values.items()) > 65536:
            raise FleetError("Too many credentials selected for forwarding")
        sensitive = vault.redaction_secrets(fleet) | values
        result = await self.run_job(lease, req.command, values, req.timeout_sec)
        for k in ("stdout", "stderr"):
            result[k] = redact(result[k], sensitive)[:16384]
        return result

    def _record_error(self, s: Snapshot | None, action: str, err: FleetError) -> None:
        if s is None:
            return
        s.last_error = str(err)
        s.quota.stale = True
        if action == "finish_login" and (s.login_id or self.auth.pending_login):
            s.auth_state = "logging_in"
        elif action == "refresh_status" and err.status in (401, 403):
            s.auth_state = "error"
        self.save(s)

    async def _forget(self) -> None:
        await self.auth.forget()
        self.save(Snapshot())

    async def aclose(self) -> None:
        if self.auth.pending_login:
            await self._action("cancel_login", {}, False, self.auth.login_id)

    async def action(self, action: str, payload: dict, agent: bool) -> dict:
        return await self._action(action, payload, agent, None)

    async def _action(
        self, action: str, payload: dict, agent: bool, owned_login: str | None
    ) -> dict:
        if self.scope.multi_user:
            raise FleetError("Colab host profiles require single-user mode", 403)
        if agent and action not in (
            "status",
            "refresh_status",
            "acquire",
            "adopt",
            "exec",
            "release",
        ):
            raise FleetError("Agent cannot change the bound account", 403)
        ensure_private_dir(self.scope.root)
        lock = FileLock(str(self.scope.root / "colab.lock"), thread_local=False)
        try:
            lock.acquire(timeout=0)
        except Timeout:
            raise FleetError("Another Fleet Colab action is in progress", 409) from None
        s = None
        try:
            s = self.load()
            if action not in ("acquire", "adopt", "release", "exec") and payload:
                raise FleetError("Unexpected Colab parameters")
            if action == "status":
                return s.public(True)
            release_req = (
                Release.model_validate(payload) if action == "release" else None
            )
            if self.auth.pending_login and self.auth.login_id != s.login_id:
                self.auth.close()
            if owned_login is not None and s.login_id != owned_login:
                return s.public(True)
            self.auth.browser_exe = s.browser_executable
            self.auth.browser_target = s.browser_target
            self.auth.launcher = s.launcher
            if action == "open_login":
                if (
                    s.auth_state == "logging_in"
                    and s.browser_executable
                    and s.login_id
                    and await asyncio.to_thread(self.auth.is_profile_in_use)
                ):
                    # An explicit reopen transfers cleanup ownership, not the browser process.
                    if self.auth.login_id != s.login_id:
                        self.auth.login_id = uuid4().hex
                        s.login_id = self.auth.login_id
                        self.save(s)
                    return s.public(True)
                if s.auth_state != "logging_in":
                    s.before_login = s.auth_state
                await self.auth.open()
                s.browser_executable = self.auth.browser_exe
                s.browser_target = self.auth.browser_target
                s.launcher = self.auth.launcher
                s.login_id = self.auth.login_id
                s.auth_state = "logging_in"
            elif action == "finish_login":
                if s.auth_state != "logging_in":
                    raise FleetError("Open the Colab login window first", 409)
                async with self.auth.page(s.user, CLOSE_LOGIN):
                    s.browser_executable = self.auth.browser_exe
                    s.browser_target = self.auth.browser_target
                    await self.refresh(s, True)
                self.auth.close()
                s.launcher = None
                self.auth.launcher = None
                s.login_id = ""
            elif action == "cancel_login":
                self.auth.close()
                s.login_id = ""
                s.auth_state = "authenticated" if s.subject else "unauthenticated"
            elif action == "forget_login":
                if any(l.live for l in s.leases):
                    if await asyncio.to_thread(self.auth.is_profile_in_use):
                        raise FleetError(PROFILE_BUSY, 409)
                    raise FleetError(
                        "Resolve all Colab leases before forgetting login", 409
                    )
                # Keep both filesystem deletion and the state reset inside the transaction on cancellation.
                deletion = asyncio.create_task(self._forget())
                cancelled = False
                while not deletion.done():
                    try:
                        await asyncio.shield(deletion)
                    except asyncio.CancelledError:
                        cancelled = True
                deletion.result()
                if cancelled:
                    raise asyncio.CancelledError
                return self.state()
            elif release_req and release_req.detach_only:
                lease = self.target(s, release_req.lease_id, None)
                if not lease.adopted:
                    raise FleetError(
                        "Only adopted runtimes can be detached without releasing them",
                        400,
                    )
                lease.mark_released()
                s.quota.stale = True
            elif action in ("refresh_status", "acquire", "adopt", "exec", "release"):
                if s.auth_state == "logging_in":
                    raise FleetError(
                        "Close the Colab browser window and finish or cancel login first",
                        409,
                    )
                if not s.subject:
                    if await asyncio.to_thread(self.auth.is_profile_in_use):
                        raise FleetError(PROFILE_BUSY, 409)
                    raise FleetError(
                        "Finish binding your Google account in Fleet first", 401
                    )
                async with self.auth.page(s.user, PROFILE_BUSY):
                    if (
                        not s.browser_executable
                        or not s.browser_target
                        or s.launcher is not None
                    ):
                        s.browser_executable = self.auth.browser_exe
                        s.browser_target = self.auth.browser_target
                        s.launcher = None
                        self.auth.launcher = None
                        self.save(s)
                    if action == "refresh_status":
                        await self.refresh(s, False)
                    elif action in ("acquire", "adopt"):
                        out = (
                            await self.acquire(s, Acquire.model_validate(payload))
                            if action == "acquire"
                            else await self.adopt(s, Adopt.model_validate(payload))
                        )
                        s.last_error = ""
                        self.save(s)
                        return out
                    elif action == "exec":
                        return await self.execute(s, Exec.model_validate(payload))
                    elif release_req:
                        await self.release(
                            s, self.target(s, release_req.lease_id, None)
                        )
            else:
                raise FleetError("Unknown Colab action")
            s.last_error = ""
            self.save(s)
            return self.state()
        except ValidationError:
            raise FleetError("Invalid Colab action parameters", 422) from None
        except (BrowserUnavailableError, BrowserLaunchError) as exc:
            # A missing Chromium error can also recommend `playwright install chromium`.
            detail = str(exc).casefold()
            message = "Managed Chromium/Chrome/Edge browser could not start; close conflicting Colab login windows or install Chromium."
            if isinstance(exc, BrowserUnavailableError):
                cause = exc.__cause__ or exc.__context__
                missing = (
                    re.search(
                        r"\bplaywright(?: package)?(?:, which)? (?:is )?(?:not installed|not found|missing)\b"
                        r"|no module named ['\"]playwright['\"]|missing (?:the )?playwright package\b",
                        detail,
                    )
                    is not None
                )
                if isinstance(cause, ImportError):
                    missing = (
                        isinstance(cause, ModuleNotFoundError)
                        and cause.name == "playwright"
                    )
                    if not missing:
                        message = "Playwright could not be imported in the active KohakuTerrarium runtime; repair or reinstall playwright and its dependencies."
                if missing:
                    message = "Playwright is not installed in the active KohakuTerrarium runtime; install playwright or reinstall kohaku-fleet."
            err = FleetError(message, 503)
            self._record_error(s, action, err)
            raise err from None
        except Exception as exc:  # noqa: BLE001 - Browser diagnostics can contain secrets.
            err = (
                exc
                if isinstance(exc, FleetError)
                else FleetError(
                    "Colab operation interrupted; check the login, browser and network, then refresh",
                    502,
                )
            )
            self._record_error(s, action, err)
            raise err from None
        finally:
            lock.release()


_managers: dict[tuple[Path, bool], ColabManager] = {}
_guard = Lock()


def manager(scope: Scope) -> ColabManager:
    with _guard:
        key = scope.root, scope.multi_user
        if key not in _managers:
            _managers[key] = ColabManager(scope)
        return _managers[key]


def colab_state(scope: Scope) -> dict:
    return Snapshot().public(False) if scope.multi_user else manager(scope).state()
