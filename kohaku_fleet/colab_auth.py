"""Scoped Chromium access to the signed-in user's Colab session frontend."""

from __future__ import annotations

import asyncio
import base64
import json
import os
import re
import secrets
import shutil
import stat
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from contextvars import ContextVar
from pathlib import Path
from subprocess import DEVNULL, Popen
from typing import Literal
from urllib.parse import SplitResult, unquote, urlsplit
from urllib.request import getproxies, proxy_bypass

from filelock import FileLock, Timeout
from kohakuterrarium.browser.errors import (
    BrowserError,
    BrowserLaunchError,
    BrowserTimeoutError,
    BrowserUnavailableError,
)
from kohakuterrarium.browser.options import BrowserOptions
from kohakuterrarium.browser.policy import NetworkPolicy
from kohakuterrarium.browser.profiles import ProfileClaim, claim_profile
from kohakuterrarium.browser.proxy import FilteringProxy, Streams
from kohakuterrarium.browser.session import BrowserSession

from .colab_browser import (
    NativeLauncher,
    installed_browsers,
    profile_in_use,
    validate_pinned_browser,
)
from .colab_manager import GPU_OPTIONS
from .models import FleetError, Scope
from .vault import ensure_private_dir, restrict_windows_acl

BROWSER_ERRORS = (BrowserUnavailableError, BrowserLaunchError)


def browser_failure(exc: Exception) -> FleetError:
    if isinstance(exc, BrowserUnavailableError):
        cause = exc.__cause__ or exc.__context__
        if isinstance(cause, ImportError):
            if isinstance(cause, ModuleNotFoundError) and cause.name == "playwright":
                return FleetError(
                    "Install Playwright in the active KT runtime or reinstall kohaku-fleet.",
                    503,
                )
            return FleetError(
                "Repair Playwright and its dependencies in the active KT runtime.", 503
            )
        if re.search(
            r"\bplaywright(?: package)?(?:, which)? (?:is )?(?:not installed|not found|missing)\b|no module named [\x27\x22]playwright[\x27\x22]",
            str(exc),
            re.IGNORECASE,
        ):
            return FleetError(
                "Install Playwright in the active KT runtime or reinstall kohaku-fleet.",
                503,
            )
    return FleetError(
        "Managed Chromium/Chrome/Edge could not start; close conflicting Colab windows or install Chromium.",
        503,
    )


COLAB = "https://colab.research.google.com"
CLOSE_LOGIN = (
    "Please close the Colab login browser window first, then click Complete Login."
)
PROFILE_BUSY = (
    "The Colab profile is in use. Close its browser window before continuing."
)
_HOSTS = (
    "colab.research.google.com",
    "accounts.google.com",
    "*.google.com",
    "*.googleapis.com",
    "*.gstatic.com",
)
Action = Literal[
    "status", "prepare", "lookup", "acquire", "adopt", "connection", "release"
]

# Only fixed first-party routes, generated notebook IDs and the lease's own endpoint.
# Google cookies and request challenges stay inside the browser. Only the leased
# runtime's delegated Jupyter connection is consumed by the local transport.
_PAGE = r"""async ({action, nbh, gpu, high_mem, adopted, endpoint, expected, excluded=[], nonce}) => {
 const reply=(status,data={})=>({fleet:nonce,status,data});
 if(location.origin!=='https://colab.research.google.com')return reply(401);
 const page=new URL(location.href);
 const user=page.searchParams.get('authuser') || page.pathname.match(/^\/u\/(\d+)\//)?.[1] || '0';
 if(!/^\d{1,3}$/.test(user))return reply(401);
 const account=()=>{
   const roots=[document];
   for(let i=0;i<roots.length && i<100;i++){
     const root=roots[i];
     for(const a of root.querySelectorAll('a[href*="accounts.google.com/SignOutOptions"], [aria-label*="Google Account"], [aria-label*="Google 帐号"], [aria-label*="Google 账号"], [aria-label*="Google 帳戶"]')){
       const m=((a.getAttribute('aria-label')||'')+' '+(a.getAttribute('title')||'')).match(/[\w.!#$%&'*+\/=?^`{|}~-]+@[\w.-]+\.[a-z]{2,}/i);
       if(m)return m[0].toLowerCase();
     }
     for(const el of root.querySelectorAll('*'))if(el.shadowRoot)roots.push(el.shadowRoot);
   }
   return '';
 };
 let email=account();
 for(let i=0;!email && i<10;i++){await new Promise(resolve=>setTimeout(resolve,250));email=account();}
 const tag=email?Array.from(new Uint8Array(await crypto.subtle.digest('SHA-256',new TextEncoder().encode(email))),b=>b.toString(16).padStart(2,'0')).join(''):'';
 if(expected && tag!==expected)return reply(403);
 const call=async(path,query={},token=null)=>{
   const url=new URL('/tun/m/'+path,location.origin);url.search=new URLSearchParams({...query,authuser:user});
   const headers={Accept:'application/json'};if(token)headers['X-Goog-Colab-Token']=token;
   // Colab expects a bodyless POST. An empty string would add a text/plain Content-Type.
   const r=await fetch(url,{method:token?'POST':'GET',headers,redirect:'error',cache:'no-store',credentials:'same-origin'});
   if(!r.ok)throw {status:r.status};
   // Unassign has no response payload we depend on; verify removal separately.
   if(token && path.startsWith('unassign/'))return {};
   const text=(await r.text()).replace(/^\)\]}'[^\n]*\n/,'').trim();return text?JSON.parse(text):{};
 };
 const validEndpoint=value=>typeof value==='string' && /^[\w-]{1,160}$/.test(value);
 const inventory=async()=>{
   const {assignments}=await call('assignments');
   if(!Array.isArray(assignments)||!assignments.every(r=>validEndpoint(r?.endpoint))||
      new Set(assignments.map(r=>r.endpoint)).size!==assignments.length)throw {status:502};
   return assignments;
 };
 const label=v=>{if(v==null)return '';if(typeof v!=='string'||!/^[A-Za-z0-9 _.-]{0,48}$/.test(v))throw {status:502};return v;};
 const enumLabel=(value,names)=>{
   if(value===undefined)return '';
   if(typeof value==='string')return label(value);
   if(Number.isInteger(value) && value>=0 && value<names.length)return names[value];
   throw {status:502};
 };
 const shapeLabel=value=>{
   const shape=enumLabel(value,['standard','hm']);
   switch(shape.toUpperCase()){
     case 'STANDARD': case 'SHAPE_STANDARD': return 'standard';
     case 'HIGH_RAM': case 'SHAPE_HIGHMEM': case 'HM': return 'hm';
     default: return shape;
   }
 };
 const summary=r=>({endpoint:r.endpoint,accelerator:label(r.accelerator??r.acc),
   variant:enumLabel(r.variant,['DEFAULT','GPU','TPU']),shape:shapeLabel(r.machineShape??r.shape)});
 const usable=info=>typeof info?.url==='string' && !!info.url && typeof info.token==='string' && !!info.token;
 const unassign=async()=>{
   const path='unassign/'+encodeURIComponent(endpoint);
   const challenge=await call(path);
   if(typeof challenge.token!=='string'||!challenge.token)return reply(409);
   await call(path,{},challenge.token);
   return (await inventory()).some(r=>r.endpoint===endpoint)?reply(409):reply(200,{released:true});
 };
 try {
   if(!tag)return reply(401);
   if(action==='status'){
     const [x,rows]=await Promise.all([call('ccu-info'),inventory()]);
     const {currentBalance,consumptionRateHourly,assignmentsCount}=x;
     if(![currentBalance,consumptionRateHourly,assignmentsCount].every(n=>n==null || (typeof n==='number' && Number.isFinite(n) && n>=0)))return reply(502);
     return reply(200,{tag,user,currentBalance,consumptionRateHourly,assignmentsCount,tier:x.subscriptionTier||x.tier||'unknown',assignments:rows.map(summary)});
   }
   if(!expected)return reply(400);
   if(action==='adopt'||adopted===true){
     if(!validEndpoint(endpoint))return reply(400);
     const found=(await inventory()).find(r=>r.endpoint===endpoint);
     if(action==='lookup')return reply(200,{endpoint:found?endpoint:null,listed:!!found,unexpected:false});
     if(!found)return reply(404);
     if(action==='release')return await unassign();
     if(!usable(found.runtimeProxyInfo))return reply(502);
     if(action==='adopt')return reply(200,summary(found));
     if(action==='connection')return reply(200,{url:found.runtimeProxyInfo.url,token:found.runtimeProxyInfo.token});
     return reply(400);
   }
   if(!/^[\w.-]{44}$/.test(nbh)||!__GPU_OPTIONS__.includes(gpu))return reply(400);
   const requestHighMem=high_mem===true && gpu!=='L4';
   const query={nbh,variant:'GPU',accelerator:gpu,...(requestHighMem?{shape:'hm'}:{})};
   const owned=await call('assign',query);
   const known=validEndpoint(owned.endpoint);
   if(known && 'nbh' in owned && owned.nbh!==nbh)return reply(409);
   if(!known && (owned.endpoint!=null || owned.nbh!==nbh || typeof owned.token!=='string' || !owned.token)) return reply(502);
   const matchesGpu=typeof owned.acc==='string' && owned.acc.toUpperCase()===gpu &&
                    typeof owned.variant==='string' && owned.variant.toUpperCase()==='GPU' &&
                    (!requestHighMem || owned.shape==null || owned.shape==='hm');
   if(action==='prepare'){
     if(known)return reply(409);
     if(!matchesGpu)return reply(412);
     return reply(200,{excluded:(await inventory()).map(x=>x.endpoint)});
   }
   if(known && excluded.includes(owned.endpoint))return reply(409);
   if(action==='acquire'){
     if(known)return reply(200,{notSubmitted:true});
     if(!matchesGpu)return reply(412);
     const rows=await inventory();
     // Never POST when the inventory differs from the durable exclusion set.
     if(rows.length!==excluded.length||rows.some(x=>!excluded.includes(x.endpoint)))return reply(200,{notSubmitted:true});
     const created=await call('assign',query,owned.token);
     if(!validEndpoint(created.endpoint)||excluded.includes(created.endpoint))return reply(409);
     return reply(200,{endpoint:created.endpoint,existing:false});
   }
   if(action==='lookup'){
     const rows=await inventory();
     return reply(200,{
       endpoint:known?owned.endpoint:null,
       listed:!!endpoint && rows.some(x=>x.endpoint===endpoint),
       unexpected:rows.some(x=>!excluded.includes(x.endpoint))
     });
   }
   if(!known||owned.endpoint!==endpoint)return reply(409);
   if(action==='connection'){
     let info=owned.runtimeProxyInfo;
     if(!usable(info)){
       // The notebook lookup above must confirm ownership before consulting account-wide inventory.
       const matches=(await inventory()).filter(row=>row.endpoint===endpoint);
       if(matches.length!==1)return reply(409);
       info=matches[0].runtimeProxyInfo;
       if(!usable(info))return reply(502);
     }
     return reply(200,{url:info.url,token:info.token});
   }
   if(action==='release')return await unassign();
   return reply(400);
 } catch(e){ return reply(Number.isInteger(e.status)?e.status:502); }
}""".replace("__GPU_OPTIONS__", json.dumps(GPU_OPTIONS))


class _UpstreamFilteringProxy(FilteringProxy):
    def __init__(self, policy: NetworkPolicy, upstream: SplitResult) -> None:
        self._proxy_host = upstream.hostname
        self._proxy_port = upstream.port or 80
        self._auth_header = b""
        if upstream.username is not None:
            auth = unquote(upstream.username) + ":" + unquote(upstream.password or "")
            self._auth_header = (
                b"Proxy-Authorization: Basic "
                + base64.b64encode(auth.encode())
                + b"\r\n"
            )
        self._use_proxy = ContextVar("fleet_colab_connect", default=False)
        super().__init__(policy, dialer=self._dial)

    async def _open(
        self, policy: NetworkPolicy, method: str, host: str, port: int
    ) -> tuple[Streams, str]:
        use_proxy = method == "CONNECT" and not await asyncio.to_thread(
            proxy_bypass, host
        )
        token = self._use_proxy.set(use_proxy)
        try:
            # Let KT resolve, check, pin and audit the peer even when using an upstream.
            return await super()._open(policy, method, host, port)
        finally:
            self._use_proxy.reset(token)

    async def _dial(self, address: str, port: int) -> Streams:
        if not self._use_proxy.get():
            return await asyncio.open_connection(address, port)
        peer = f"[{address}]:{port}" if ":" in address else f"{address}:{port}"
        reader, writer = await asyncio.open_connection(
            self._proxy_host, self._proxy_port
        )
        try:
            writer.write(
                f"CONNECT {peer} HTTP/1.1\r\nHost: {peer}\r\n".encode("ascii")
                + self._auth_header
                + b"\r\n"
            )
            await writer.drain()
            header = await reader.readuntil(b"\r\n\r\n")
            if (
                re.fullmatch(
                    rb"HTTP/1\.[01] 200(?: [^\r\n]*)?", header.split(b"\r\n", 1)[0]
                )
                is None
            ):
                raise OSError("Colab upstream proxy rejected CONNECT")
            return reader, writer
        except (asyncio.IncompleteReadError, asyncio.LimitOverrunError):
            writer.close()
            raise OSError("Invalid Colab upstream proxy response") from None
        except BaseException:
            writer.close()
            raise


def _proxy_factory(policy: NetworkPolicy) -> FilteringProxy:
    proxies = getproxies()
    for scheme in ("https", "http"):
        raw = proxies.get(scheme, "")
        if raw.lower().startswith("http://"):
            try:
                url = urlsplit(raw)
                if (
                    url.hostname
                    and url.port != 0
                    and url.path in ("", "/")
                    and not url.query
                    and not url.fragment
                ):
                    return _UpstreamFilteringProxy(policy, url)
            except ValueError:
                pass
            raise FleetError("Invalid Colab upstream HTTP proxy configuration", 502)
    return FilteringProxy(policy)


def find_system_browser() -> str:
    for candidate in installed_browsers():
        return str(candidate)
    raise FleetError(
        "No supported system Chrome or Edge browser was found for Colab login.", 503
    )


class ColabAuth:
    def __init__(self, scope: Scope) -> None:
        self.scope = scope
        self.profile = scope.root / "colab-profile"
        self.current: BrowserSession | None = None
        self.native_proc: Popen | None = None
        self.browser_exe = ""
        self.browser_target = ""
        self.launcher: NativeLauncher | None = None
        self.login_id = ""

    @property
    def pending_login(self) -> bool:
        return bool(self.login_id)

    def is_profile_in_use(self) -> bool:
        if self.native_proc is not None and self.native_proc.poll() is None:
            return True
        if self.launcher is not None and self.launcher.running():
            return True
        return profile_in_use(self.profile)

    def select_browser(self) -> str:
        self.browser_exe = (
            validate_pinned_browser(self.browser_exe)
            if self.browser_exe
            else find_system_browser()
        )
        target = str(Path(self.browser_exe).resolve(strict=True))
        if self.browser_target and Path(target) != Path(self.browser_target):
            raise FleetError(
                "The system browser launcher has changed target. Restore the browser used for this Colab profile.",
                503,
            )
        self.browser_target = target
        return self.browser_exe

    def _profile_guard(self) -> FileLock:
        lock = FileLock(str(self.scope.root / "colab-profile.lock"), thread_local=False)

        try:
            lock.acquire(timeout=0)
        except Timeout:
            raise FleetError(PROFILE_BUSY, 409) from None
        return lock

    def _verify_profile_path(self, message: str) -> None:
        root = self.scope.config_root
        try:
            base = root.resolve()
            rel = self.profile.relative_to(root)
            if not rel.parts or ".." in rel.parts:
                raise FleetError(message, 403)
            part = root
            for name in rel.parts:
                part = part / name
                try:
                    info = part.lstat()
                except FileNotFoundError:
                    break
                # lstat also identifies Windows junctions on Python 3.11.
                if stat.S_ISLNK(info.st_mode) or (
                    os.name == "nt"
                    and info.st_reparse_tag == stat.IO_REPARSE_TAG_MOUNT_POINT
                ):
                    raise FleetError(message, 403)
            if self.profile.resolve() != base / rel:
                raise FleetError(message, 403)
        except (OSError, ValueError, RuntimeError):
            raise FleetError(message, 403) from None

    def _prepare_profile(self) -> None:
        self._verify_profile_path("Unsafe Colab browser profile")
        ensure_private_dir(self.profile)
        if os.name == "nt":
            restrict_windows_acl(self.profile, True)

    def _browser(self) -> BrowserSession:
        self._prepare_profile()
        return BrowserSession(
            BrowserOptions.from_mapping(
                {
                    "profile_dir": str(self.profile),
                    "headless": True,
                    "executable_path": self.select_browser(),
                    "allow_hosts": list(_HOSTS),
                    "allow_private": False,
                    "allow_loopback": False,
                    "action_timeout_s": 90,
                }
            ),
            proxy_factory=_proxy_factory,
        )

    async def _navigate(self, browser: BrowserSession, user: str) -> None:
        if not user.isascii() or not user.isdigit() or len(user) > 3:
            raise FleetError("Invalid Colab account selector")
        result = await browser.navigate(
            COLAB + ("/" if user == "0" else "/?authuser=" + user)
        )
        if result.is_error:
            raise FleetError("Colab page unavailable; check browser and network", 502)

    async def open(self) -> None:
        lock = self._profile_guard()
        try:
            if await asyncio.to_thread(self.is_profile_in_use):
                if self.pending_login:
                    return
                raise FleetError(PROFILE_BUSY, 409)
            exe = self.select_browser()
            self._prepare_profile()
            # Do not overlap an asynchronously closing KT-managed browser.
            claim = await self._claim_for_native()
            try:
                # No await between spawn and recording the handle while we own the profile claim.
                self.native_proc = Popen(  # noqa: ASYNC220
                    [
                        exe,
                        f"--user-data-dir={self.profile}",
                        "--no-first-run",
                        "--no-default-browser-check",
                        COLAB + "/",
                    ],
                    shell=False,
                    stdin=DEVNULL,
                    stdout=DEVNULL,
                    stderr=DEVNULL,
                )
            except OSError:
                raise FleetError(
                    "Could not open the system browser for Colab login.", 503
                ) from None
            finally:
                claim.drop()
            self.launcher = NativeLauncher.capture(self.native_proc.pid)
            self.login_id = secrets.token_hex(16)
        finally:
            lock.release()

    async def _claim_for_native(self) -> ProfileClaim:
        try:
            return await claim_profile(str(self.profile))
        except BrowserUnavailableError:
            raise FleetError(PROFILE_BUSY, 409) from None

    def close(self) -> None:
        # The user owns the native window. Do not kill browser processes on cancel.
        self.login_id = ""
        self.native_proc = None

    @asynccontextmanager
    async def page(self, user: str, busy_message: str) -> AsyncIterator[None]:
        lock = self._profile_guard()
        browser = None
        try:
            if await asyncio.to_thread(self.is_profile_in_use):
                raise FleetError(busy_message, 409)
            browser = self._browser()
            await self._navigate(browser, user)
            self.current = browser
            yield
        finally:
            self.current = None
            try:
                if browser:
                    await browser.close()
            finally:
                lock.release()

    async def call(self, action: Action, params: dict) -> dict:
        browser = self.current
        if browser is None:
            raise FleetError("Colab session is closed", 409)
        nonce = secrets.token_hex(16)
        script = (
            "("
            + _PAGE
            + ")("
            + json.dumps(params | {"action": action, "nonce": nonce}, ensure_ascii=True)
            + ")"
        )
        try:
            result = await browser.evaluate(script)
        except BrowserTimeoutError:
            raise FleetError(
                "Colab request timed out; allocation may still have completed. Refresh to reconcile before retrying.",
                504,
            ) from None
        except (BrowserLaunchError, BrowserUnavailableError):
            raise
        except BrowserError:
            raise FleetError(
                "Colab page request interrupted; refresh to reconcile", 502
            ) from None
        origin = urlsplit(str(result.meta.get("url", "")))
        if (
            result.is_error
            or origin.scheme != "https"
            or origin.netloc
            not in ("colab.research.google.com", "colab.research.google.com:443")
        ):
            raise FleetError("Sign in and return to the Colab page", 401)
        for line in result.text.splitlines():
            if not line.lstrip().startswith("{") or nonce not in line:
                continue
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if not isinstance(row, dict) or row.get("fleet") != nonce:
                continue
            status = row.get("status")
            if not isinstance(status, int):
                break
            if status == 200 and isinstance(row.get("data"), dict):
                return row["data"]
            message = {
                401: "Colab sign-in expired",
                403: "Account changed or Google refused access; rebind the owning account",
                404: "The runtime is no longer listed for the bound Colab account",
                409: "Colab assignment identity or release could not be confirmed",
                412: "Requested GPU is unavailable or account assignment limit reached",
                429: "Colab capacity or request rate limit reached",
                503: (
                    "Colab service unavailable: regional capacity may be exhausted, or the Colab Terms of Service may need acceptance at colab.research.google.com. Retry later, try another GPU or standard memory, or adopt a runtime started in the browser."
                ),
                504: "Colab timed out; allocation may still have completed. Refresh to reconcile before requesting another runtime.",
            }.get(status, "Colab page did not complete the operation")
            raise FleetError(
                message, status if type(status) is int and 400 <= status <= 599 else 502
            )
        raise FleetError(
            "Unrecognized Colab page response; no command will be replayed automatically",
            502,
        )

    async def forget(self) -> None:
        lock = self._profile_guard()
        try:
            self._verify_profile_path("Unsafe profile cleanup path")
            if await asyncio.to_thread(self.is_profile_in_use):
                raise FleetError(
                    "Close the Colab login browser window before forgetting login.", 409
                )
            if self.profile.exists():
                claim = await self._claim_for_native()
                try:
                    await asyncio.to_thread(shutil.rmtree, self.profile)
                finally:
                    claim.drop()
            self.close()
            self.browser_exe = ""
            self.browser_target = ""
            self.launcher = None
        finally:
            lock.release()
