"""Jupyter transport for a kernel delegated by the scoped Colab browser."""

from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from datetime import UTC, datetime
from urllib.parse import urlsplit
from uuid import uuid4

import httpx
from websockets.asyncio.client import connect
from websockets.exceptions import WebSocketException

from .models import FleetError

GPU_VERIFY = "nvidia-smi --query-gpu=name,memory.total --format=csv,noheader,nounits"


class RemoteError(FleetError):
    def __init__(self, status: int) -> None:
        message = {
            401: "Google authorization expired; sign in again",
            403: "Google denied the Colab scope or API access",
            404: "Colab resource not found",
            409: "Colab resource already exists",
            429: "Colab capacity or rate limit reached",
        }.get(status, "Google Colab could not complete the request")
        super().__init__(message, status)


async def request(method: str, url: str, **kwargs) -> dict:
    try:
        async with httpx.AsyncClient(
            trust_env=False, follow_redirects=False, timeout=20
        ) as client:
            response = await client.request(method, url, **kwargs)
        if not response.is_success:
            raise RemoteError(
                response.status_code if response.status_code >= 400 else 502
            )
        text = response.text
        data = json.loads(text) if text.strip() else {}
        if not isinstance(data, dict):
            raise FleetError("Invalid Google API response", 502)
        return data
    except (httpx.HTTPError, ValueError):
        raise FleetError(
            "Colab connection or response failed; refresh before retrying", 502
        ) from None


# Sensitive inputs use the private stdin channel, never notebook history or shell argv.
_KERNEL = """import getpass, json, os, signal, subprocess, tempfile

def _fleet_run():
    payload = json.loads(getpass.getpass("Fleet job input"))
    env = {**os.environ, **payload["env"]}
    with tempfile.TemporaryFile() as out, tempfile.TemporaryFile() as err:
        proc = subprocess.Popen(["/bin/sh", "-s"], stdin=subprocess.PIPE, stdout=out, stderr=err, env=env, start_new_session=True)
        try:
            proc.communicate(payload["command"].encode(), timeout=payload["timeout"])
            code = proc.returncode
        except subprocess.TimeoutExpired:
            os.killpg(proc.pid, signal.SIGKILL)
            proc.wait()
            code = 124
        def read(stream):
            stream.seek(0)
            raw = stream.read(16385)
            if len(raw) > 16384:
                if payload['env']:
                    return '[output truncated]'
                raw = raw[:16384].rpartition(b"\\n")[0] + b"\\n[output truncated]"
            return raw.decode("utf-8", "replace")
        return {"exit_code": code, "stdout": read(out), "stderr": read(err)}
print(json.dumps(_fleet_run(), ensure_ascii=True))
"""


class _DirectSocket(connect):
    def process_redirect(self, exc: Exception) -> Exception:
        return exc


def _kernel_base(info: dict) -> tuple[str, dict[str, str]]:
    url, token = info.get("url"), info.get("token")
    if not isinstance(url, str) or not isinstance(token, str) or not token:
        raise FleetError("Colab did not return a kernel connection", 502)
    parts = urlsplit(url)
    if (
        parts.scheme != "https"
        or not parts.hostname
        or parts.username is not None
        or parts.query
        or parts.fragment
        or parts.port not in (None, 443)
        or not parts.hostname.endswith(
            (
                ".colab.googleusercontent.com",
                ".colab.google.com",
                ".colab.dev",
                ".colab.google",
            )
        )
    ):
        raise FleetError("Unrecognized Colab kernel origin; no credentials sent", 502)
    return url.rstrip("/"), {"X-Colab-Runtime-Proxy-Token": token}


def _packet(kind: str, channel: str, session: str, content: dict, parent: dict) -> dict:
    return {
        "header": {
            "msg_id": uuid4().hex,
            "msg_type": kind,
            "session": session,
            "username": "fleet",
            "date": datetime.now(UTC).isoformat(),
            "version": "5.3",
        },
        "parent_header": parent,
        "metadata": {},
        "content": content,
        "channel": channel,
        "buffers": [],
    }


async def kernel_exec(
    info: dict, command: str, values: dict[str, str], timeout: int
) -> dict:
    base, headers = _kernel_base(info)
    created = await request(
        "POST", base + "/api/kernels", headers=headers, json={"name": "python3"}
    )
    kid = created.get("id")
    if not isinstance(kid, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,100}", kid):
        raise FleetError("Invalid kernel identifier from Colab", 502)
    session = uuid4().hex
    url = (
        base.replace("https://", "wss://", 1)
        + f"/api/kernels/{kid}/channels?session_id={session}"
    )
    start = time.monotonic()
    quiet = logging.getLogger("kohaku_fleet.private_kernel_frames")
    quiet.disabled = True
    try:
        async with (
            asyncio.timeout(timeout + 65),
            _DirectSocket(
                url,
                additional_headers=headers,
                proxy=None,
                logger=quiet,
                ping_interval=None,
                open_timeout=45,
                close_timeout=3,
                max_size=1024 * 1024,
            ) as ws,
        ):
            msg = _packet(
                "execute_request",
                "shell",
                session,
                {
                    "code": _KERNEL,
                    "silent": False,
                    "store_history": False,
                    "user_expressions": {},
                    "allow_stdin": True,
                    "stop_on_error": True,
                },
                {},
            )
            await ws.send(json.dumps(msg))
            output = ""
            supplied = idle = replied = False
            while not (idle and replied):
                row = json.loads(await ws.recv())
                if (
                    not isinstance(row, dict)
                    or row.get("parent_header", {}).get("msg_id")
                    != msg["header"]["msg_id"]
                ):
                    continue
                header = row["header"]
                kind = header["msg_type"]
                body = row["content"]
                if (
                    kind == "input_request"
                    and not supplied
                    and row.get("channel") == "stdin"
                    and body.get("password") is True
                    and body.get("prompt") == "Fleet job input"
                ):
                    job = json.dumps(
                        {"env": values, "command": command, "timeout": timeout}
                    )
                    await ws.send(
                        json.dumps(
                            _packet(
                                "input_reply", "stdin", session, {"value": job}, header
                            )
                        )
                    )
                    supplied = True
                elif kind == "stream" and body.get("name") == "stdout":
                    output += body["text"]
                    if len(output) > 220000:
                        raise ValueError
                elif kind == "execute_reply":
                    if body.get("status") != "ok":
                        raise FleetError(
                            "Remote kernel did not complete the command", 502
                        )
                    replied = True
                elif kind == "status" and body.get("execution_state") == "idle":
                    idle = True
            result = json.loads(output)
            if (
                not supplied
                or not isinstance(result, dict)
                or type(result.get("exit_code")) is not int
                or not all(isinstance(result.get(k), str) for k in ("stdout", "stderr"))
            ):
                raise ValueError
            return {k: result[k] for k in ("exit_code", "stdout", "stderr")} | {
                "ok": result["exit_code"] == 0,
                "duration_ms": round((time.monotonic() - start) * 1000),
            }
    except TimeoutError:
        raise FleetError(
            "Kernel timed out; command completion is unknown", 504
        ) from None
    except (KeyError, TypeError, ValueError, OSError, WebSocketException):
        raise FleetError(
            "Kernel connection failed; do not replay commands automatically", 502
        ) from None
    finally:
        try:
            await request("DELETE", base + f"/api/kernels/{kid}", headers=headers)
        except FleetError as exc:
            if exc.status != 404:
                logging.getLogger(__name__).warning(
                    "Colab kernel cleanup not confirmed (status %s)", exc.status
                )
