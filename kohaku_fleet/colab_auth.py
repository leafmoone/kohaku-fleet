"""Scoped Chromium access to the signed-in user's Colab session frontend."""

from __future__ import annotations

import asyncio
import json
import os
import secrets
import shutil
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Literal
from urllib.parse import urlsplit

from filelock import FileLock, Timeout
from kohakuterrarium.browser.errors import (
    BrowserError,
    BrowserLaunchError,
    BrowserUnavailableError,
)
from kohakuterrarium.browser.options import BrowserOptions
from kohakuterrarium.browser.profiles import claim_profile
from kohakuterrarium.browser.session import BrowserSession

from .models import FleetError, Scope
from .vault import ensure_private_dir, restrict_windows_acl

COLAB = "https://colab.research.google.com"
_HOSTS = (
    "colab.research.google.com",
    "accounts.google.com",
    "*.google.com",
    "*.googleapis.com",
    "*.gstatic.com",
)
Action = Literal["status", "prepare", "lookup", "acquire", "connection", "release"]

# Only fixed first-party routes, generated notebook IDs and the lease's own endpoint.
# Google cookies and request challenges stay inside the browser. Only the leased
# runtime's delegated Jupyter connection is consumed by the local transport.
_PAGE = r"""async ({action, nbh, gpu, endpoint, expected, excluded=[], nonce}) => {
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
   const r=await fetch(url,{method:token?'POST':'GET',headers,...(token?{body:''}:{}),redirect:'error',cache:'no-store',credentials:'same-origin'});
   if(!r.ok)throw {status:r.status};
   const text=(await r.text()).replace(/^\)\]}'[^\n]*\n/,'').trim();return text?JSON.parse(text):{};
 };
 try {
   if(action==='status'){
     const x=await call('ccu-info');const {currentBalance,consumptionRateHourly,assignmentsCount}=x;
     if(!tag)return reply(401);
     if(![currentBalance,consumptionRateHourly,assignmentsCount].every(n=>n==null || (typeof n==='number' && Number.isFinite(n) && n>=0)))return reply(502);
     return reply(200,{tag,user,currentBalance,consumptionRateHourly,assignmentsCount,tier:x.subscriptionTier||x.tier||'unknown'});
   }
   if(!expected || !tag || !/^[\w.-]{44}$/.test(nbh)||!['T4','L4','A100'].includes(gpu))return reply(400);
   const query={nbh,variant:'GPU',accelerator:gpu};
   const owned=await call('assign',query);
   const known=typeof owned.endpoint==='string' && /^[\w-]{1,160}$/.test(owned.endpoint);
   if(!known && (owned.nbh!==nbh || typeof owned.token!=='string' || !owned.token)) return reply(502);
   if(action==='prepare'){
     if(known)return reply(409);
     if(owned.acc!==gpu || owned.variant!=='GPU')return reply(412);
     const inv=await call('assignments');
     if(!Array.isArray(inv.assignments)||!inv.assignments.every(x=>typeof x.endpoint==='string' && /^[\w-]{1,160}$/.test(x.endpoint))) return reply(502);
     return reply(200,{excluded:inv.assignments.map(x=>x.endpoint)});
   }
   if(known && excluded.includes(owned.endpoint))return reply(409);
   if(action==='acquire'){
     if(known)return reply(200,{notSubmitted:true});
     if(owned.acc!==gpu || owned.variant!=='GPU')return reply(412);
     const inventory=await call('assignments');
     if(!Array.isArray(inventory.assignments))return reply(502);
     // Never POST when the inventory differs from the durable exclusion set.
     if(inventory.assignments.some(x=>!excluded.includes(x.endpoint)))return reply(200,{notSubmitted:true});
     const created=await call('assign',query,owned.token);
     if(typeof created.endpoint!=='string'||!(/^[\w-]{1,160}$/).test(created.endpoint)||excluded.includes(created.endpoint))return reply(409);
     return reply(200,{endpoint:created.endpoint,existing:false});
   }
   if(action==='lookup'){
     const inv=await call('assignments');
     if(!Array.isArray(inv.assignments)||!inv.assignments.every(x=>typeof x.endpoint==='string'))return reply(502);
     return reply(200,{endpoint:known?owned.endpoint:null,listed:!!endpoint && inv.assignments.some(x=>x.endpoint===endpoint)});
   }
   if(!known||owned.endpoint!==endpoint)return reply(409);
   if(action==='connection'){
     const info=owned.runtimeProxyInfo;
     if(!info || !info.url || !info.token)return reply(502);
     return reply(200,{url:info.url,token:info.token});
   }
   if(action==='release'){
     const path='unassign/'+encodeURIComponent(endpoint);
     const challenge=await call(path);
     if(typeof challenge.token!=='string'||!challenge.token)return reply(409);
     await call(path,{},challenge.token);
     const list=await call('assignments');
     if(!Array.isArray(list.assignments)||list.assignments.some(x=>x.endpoint===endpoint))return reply(409);
     return reply(200,{released:true});
   }
   return reply(400);
 } catch(e){ return reply(Number.isInteger(e.status)?e.status:502); }
}"""


class ColabAuth:
    def __init__(self, scope: Scope) -> None:
        self.scope = scope
        self.profile = scope.root / "colab-profile"
        self.visible: BrowserSession | None = None
        self.current: BrowserSession | None = None
        self.loop: asyncio.AbstractEventLoop | None = None
        self.expiry: asyncio.TimerHandle | None = None
        self.profile_lock = FileLock(
            str(scope.root / "colab-profile.lock"), thread_local=False
        )

    def _claim(self) -> None:
        try:
            self.profile_lock.acquire(timeout=0)
        except Timeout:
            raise FleetError("Colab profile is open in another process", 409) from None

    def _browser(self, headless: bool) -> BrowserSession:
        if (
            self.profile.is_symlink()
            or self.profile.resolve() != self.profile.absolute()
        ):
            raise FleetError("Unsafe Colab browser profile", 403)
        ensure_private_dir(self.profile)
        if os.name == "nt":
            restrict_windows_acl(self.profile, True)
        return BrowserSession(
            BrowserOptions.from_mapping(
                {
                    "profile_dir": str(self.profile),
                    "headless": headless,
                    "allow_hosts": list(_HOSTS),
                    "allow_private": False,
                    "allow_loopback": False,
                    "action_timeout_s": 90,
                }
            )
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
        if self.visible:
            return
        self._claim()
        self.loop = asyncio.get_running_loop()
        try:
            browser = self._browser(False)
            self.visible = browser
            await self._navigate(browser, "0")
            self.expiry = self.loop.call_later(
                300, lambda: asyncio.create_task(self.close())
            )
        except BaseException:
            await self.close()
            raise

    async def close(self) -> None:
        if self.expiry:
            self.expiry.cancel()
            self.expiry = None
        browser, self.visible = self.visible, None
        try:
            if browser:
                await browser.close()
        finally:
            if self.current is None and self.profile_lock.is_locked:
                self.profile_lock.release()
            self.loop = None

    @asynccontextmanager
    async def page(self, user: str) -> AsyncIterator[None]:
        if self.visible:
            yield
            return
        self._claim()
        browser = None
        try:
            browser = self._browser(True)
            await self._navigate(browser, user)
            self.current = browser
            yield
        finally:
            self.current = None
            try:
                if browser:
                    await browser.close()
            finally:
                self.profile_lock.release()

    async def call(self, action: Action, params: dict) -> dict:
        browser = self.visible or self.current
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
                409: "Colab assignment identity or release could not be confirmed",
                412: "Requested GPU is unavailable or account assignment limit reached",
                429: "Colab capacity or request rate limit reached",
            }.get(status, "Colab page did not complete the operation")
            raise FleetError(
                message, status if type(status) is int and 400 <= status <= 599 else 502
            )
        raise FleetError(
            "Unrecognized Colab page response; no command will be replayed automatically",
            502,
        )

    async def forget(self) -> None:
        await self.close()
        self._claim()
        try:
            if self.profile.exists():
                if (
                    self.profile.is_symlink()
                    or self.profile.resolve() != self.profile.absolute()
                ):
                    raise FleetError("Unsafe profile cleanup path", 403)
                claim = await claim_profile(str(self.profile))
                try:
                    await asyncio.to_thread(shutil.rmtree, self.profile)
                finally:
                    claim.drop()
        finally:
            self.profile_lock.release()
