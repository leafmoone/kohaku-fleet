from __future__ import annotations

import asyncio
import base64
import json
import os
import re
import subprocess
from pathlib import Path, PurePosixPath, PureWindowsPath
from tempfile import TemporaryDirectory

from kohakuterrarium.modules.tool.base import (
    BaseTool,
    ExecutionMode,
    ToolContext,
    ToolResult,
)
from kohakuterrarium.terrarium.creature.host_resources import host_resources_allowed

from .cli_ssh import remote_command
from .models import FleetError, Node, Scope, flag, scope_for
from .runtime_env import node_ssh_environment
from .ssh_manager import export_script, scp_args, ssh_args
from .vault import Vault, environment, load_fleet, redact

_MAX_OUTPUT_CHARS = 65536


def _truncate(text: str, limit: int) -> tuple[str, bool]:
    if len(text) <= limit:
        return text, False
    return text[:limit] + "\n...[truncated]", True


def _node_summary(node: Node, secrets: dict[str, str]) -> dict[str, object]:
    return {
        "alias": redact(node.alias, secrets),
        "active": node.active,
        "is_primary": node.is_primary,
        "gpu_label": redact(node.gpu_label, secrets),
        "workdir": redact(node.workdir, secrets),
        "note": redact(node.note, secrets),
        "last_status": node.last_status,
        "last_gpu_summary": redact(node.last_gpu_summary, secrets),
    }


def _list_nodes(scope: Scope) -> dict[str, object]:
    fleet, vault = load_fleet(scope), Vault(scope)
    secrets = vault.redaction_secrets(fleet)
    return {
        "nodes": [_node_summary(node, secrets) for node in fleet.nodes],
        "forwardable_credentials": sorted(
            {
                name
                for entry in fleet.credentials
                if entry.forward_to_ssh
                for name in (entry.env_name, *entry.aliases)
            }
        ),
    }


def _prepare_exec(
    scope: Scope, alias: str, command: str, no_cd: bool, forward_credentials: bool
):
    fleet, vault = load_fleet(scope), Vault(scope)
    node = fleet.node(alias)
    forwarded: dict[str, str] = {}
    if forward_credentials:
        forwarded = environment(fleet, vault.values(fleet), True)
    argv = ssh_args(scope, node) + [
        "-T",
        node.alias,
        remote_command(node, [command], no_cd, bool(forwarded)),
    ]
    env = node_ssh_environment(scope, fleet, node, node.password_auth)
    stdin_bytes: bytes | None = None
    if forwarded:
        stdin_bytes = base64.b64encode(export_script(forwarded).encode()) + b"\n"
        if len(stdin_bytes) > 65536:
            raise FleetError("Too many credentials to forward in one SSH session")
    return argv, env, stdin_bytes, forwarded


class _Capture(asyncio.SubprocessProtocol):
    def __init__(self) -> None:
        self.streams = {1: bytearray(), 2: bytearray()}
        self.closed = asyncio.Event()

    def pipe_data_received(self, fd: int, data: bytes) -> None:
        # Drain both pipes even after the UTF-8 prefix and its overflow byte are full.
        buf = self.streams[fd]
        buf.extend(data[: 4 * _MAX_OUTPUT_CHARS + 1 - len(buf)])

    def connection_lost(self, exc: Exception | None) -> None:
        self.closed.set()


async def _run_process(
    argv: list[str], env: dict[str, str], data: bytes | None, timeout: int
) -> tuple[int, bool, bytes, bytes]:
    try:
        process, capture = await asyncio.get_running_loop().subprocess_exec(
            _Capture,
            *argv,
            env=env,
            stdin=subprocess.PIPE if data else subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
    except OSError as exc:
        raise FleetError(
            f"Could not start local OpenSSH ({type(exc).__name__})", 500
        ) from None
    timed_out = False
    try:
        if data:
            stdin = process.get_pipe_transport(0)
            assert isinstance(stdin, asyncio.WriteTransport)
            stdin.write(data)
            stdin.close()
        async with asyncio.timeout(timeout):
            await capture.closed.wait()
    except TimeoutError:
        timed_out = True
    finally:
        # Close our pipes (including copies inherited by helpers) and reap the local SSH child.
        process.close()
        await capture.closed.wait()
    code = process.get_returncode()
    assert code is not None
    return (
        (124 if timed_out else code),
        timed_out,
        bytes(capture.streams[1]),
        bytes(capture.streams[2]),
    )


def _output(raw: bytes, secrets: dict[str, str]) -> tuple[str, bool]:
    text = redact(raw.decode("utf-8", "replace"), secrets)
    if len(raw) > 4 * _MAX_OUTPUT_CHARS:
        # A secret may straddle the capture boundary. Do not expose its partial suffix.
        overlap = max(map(len, secrets.values()), default=0)
        return text[
            : min(_MAX_OUTPUT_CHARS, max(0, len(text) - overlap))
        ] + "\n...[truncated]", True
    return _truncate(text, _MAX_OUTPUT_CHARS)


def _result(
    scope: Scope,
    alias: str,
    forwarded: dict[str, str],
    result: tuple[int, bool, bytes, bytes],
) -> dict[str, object]:
    current = Vault(scope).redaction_secrets(load_fleet(scope))
    secrets = {
        str(i): v for i, v in enumerate(set(forwarded.values()) | set(current.values()))
    }
    code, timed_out, out, err = result
    stdout, a = _output(out, secrets)
    stderr, b = _output(err, secrets)
    return {
        "alias": redact(alias, secrets),
        "exit_code": code,
        "timed_out": timed_out,
        "stdout": stdout,
        "stderr": stderr,
        "truncated": a or b,
    }


def _parse_timeout(raw: object) -> int:
    if raw is None:
        return 120
    if isinstance(raw, bool) or not isinstance(raw, int) or not 1 <= raw <= 3600:
        raise FleetError("timeout_sec must be an integer between 1 and 3600")
    return raw


def _fetch_target(context: ToolContext, remote: str, local: object) -> Path:
    if not re.fullmatch(r"[\w./@+~ %=-]+", remote) or remote.startswith("-") or remote.endswith("/"):
        raise FleetError("remote_path must name one file, without shell syntax or wildcards")
    source = PurePosixPath(remote)
    if not source.name or ".." in source.parts or remote.endswith("/."):
        raise FleetError("remote_path must name one file without traversal")
    root = context.working_dir
    if local is None:
        store = getattr(context.agent, "session_store", None)
        if store is not None:
            root = store.artifacts_dir
        local = source.name
    if not isinstance(local, str) or not local.strip() or local.endswith(("/", "\\")):
        raise FleetError("local_path must be a relative filename")
    path = PureWindowsPath(local)
    if (
        path.anchor or not path.name or not local.isprintable() or ":" in local
        or ".." in path.parts or any(part.endswith((".", " ")) for part in path.parts)
    ):
        raise FleetError("local_path must be relative and stay inside the destination directory")
    base = root.resolve()
    parent = base.joinpath(*path.parts[:-1]).resolve()
    target = parent / path.name
    if not parent.is_relative_to(base) or target.is_symlink():
        raise FleetError("local_path escapes its destination or points to a link")
    if target.exists():
        raise FleetError("local_path already exists; choose a new filename")
    return target


def _prepare_fetch(
    scope: Scope, alias: str, remote: str, target: Path
) -> tuple[list[str], dict[str, str], str]:
    fleet = load_fleet(scope)
    node = fleet.node(alias)
    secrets = Vault(scope).redaction_secrets(fleet)
    if any(redact(value, secrets) != value for value in (remote, str(target), node.alias)):
        raise FleetError("Fetch paths and aliases must not contain Fleet credentials")
    argv = [*scp_args(scope, node), f"{node.alias}:{remote}"]
    return argv, node_ssh_environment(scope, fleet, node, node.password_auth), node.alias


async def _fetch(scope: Scope, context: ToolContext, params: dict) -> dict[str, object]:
    if params.keys() - {"alias", "remote_path", "local_path", "timeout_sec"}:
        raise FleetError("fetch accepts only alias, remote_path, local_path and timeout_sec")
    alias, remote = params.get("alias"), params.get("remote_path")
    if not isinstance(alias, str) or not alias.strip() or not isinstance(remote, str):
        raise FleetError("alias and remote_path are required for fleet_ssh fetch")
    timeout = _parse_timeout(params.get("timeout_sec"))
    target = _fetch_target(context, remote, params.get("local_path"))
    argv, env, name = await asyncio.to_thread(_prepare_fetch, scope, alias.strip(), remote, target)
    if context.path_guard and context.path_guard.check(str(target)):
        raise FleetError("Fetch destination denied by the workspace path guard", 403)
    parent = target.parent
    if parent.resolve() != parent:
        raise FleetError("Fetch destination changed before transfer")
    parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=parent, prefix=".fleet-") as directory:
        staged = Path(directory) / "download"
        code, timed_out, _, _ = await _run_process([*argv, str(staged)], env, None, timeout)
        if timed_out:
            raise FleetError("SCP fetch timed out; no file was saved", 504)
        if code or not staged.is_file() or staged.is_symlink():
            raise FleetError(f"SCP fetch failed (exit {code}); check the remote file and SSH access")
        if parent.resolve() != parent:
            raise FleetError("Fetch destination changed during transfer")
        size = staged.stat().st_size
        # Publish only complete files, without clobbering a competing writer.
        try:
            os.link(staged, target)
        except FileExistsError:
            raise FleetError("local_path already exists; choose a new filename") from None
    return {"alias": name, "local_path": str(target), "size_bytes": size}


class FleetSshTool(BaseTool):
    @property
    def tool_name(self) -> str:
        return "fleet_ssh"

    @property
    def description(self) -> str:
        return "List Fleet SSH nodes, execute a command or fetch one file from a trusted node by alias."

    needs_context = True

    @property
    def execution_mode(self) -> ExecutionMode:
        return ExecutionMode.DIRECT

    def get_parameters_schema(self) -> dict:
        return {
            "type": "object",
            "additionalProperties": False,
            "required": ["action"],
            "properties": {
                "action": {
                    "type": "string",
                    "enum": ["list", "exec", "fetch"],
                },
                "alias": {
                    "type": "string",
                    "description": "Fleet SSH node alias (required for exec and fetch).",
                },
                "remote_path": {
                    "type": "string",
                    "description": "Single remote file for fetch (no patterns).",
                },
                "local_path": {
                    "type": "string",
                    "description": "New workspace-relative filename. Omit for the remote basename in session artifacts, or workspace if unattached.",
                },
                "command": {
                    "type": "string",
                    "maxLength": 32768,
                    "description": "Remote shell command to execute (required for action='exec').",
                },
                "no_cd": {
                    "type": "boolean",
                    "description": "Skip changing into the node's configured workdir (default false).",
                },
                "forward_credentials": {
                    "type": "boolean",
                    "description": "Forward opted-in Fleet env credentials over SSH stdin (default false).",
                },
                "timeout_sec": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": 3600,
                    "description": "Command timeout in seconds (default 120, max 3600).",
                },
            },
        }

    async def _execute(self, args: dict, **kwargs: object) -> ToolResult:
        try:
            context = kwargs.get("context")
            if (
                not isinstance(context, ToolContext)
                or context.agent is None
                or context.session is None
                or not host_resources_allowed(context)
                or any(
                    k in context.runtime_services
                    for k in ("network_policy", "write_policy")
                )
            ):
                raise FleetError(
                    "Fleet SSH requires an unsandboxed host-authorized caller", 403
                )
            scope = await asyncio.to_thread(scope_for, None, False, None)
            scope.require_ssh()
            params = {k: v for k, v in args.items() if k != "_tool_call_id"}
            action = params.pop("action", None)
            if action == "list":
                if params:
                    raise FleetError("fleet_ssh list takes no extra parameters")
                result = await asyncio.to_thread(_list_nodes, scope)
                return ToolResult(
                    output=json.dumps(result, ensure_ascii=False, allow_nan=False),
                    exit_code=0,
                )
            if action == "fetch":
                result = await _fetch(scope, context, params)
                return ToolResult(output=json.dumps(result, ensure_ascii=False), exit_code=0)
            if action == "exec":
                alias = params.get("alias")
                command = params.get("command")
                if not isinstance(alias, str) or not alias.strip():
                    raise FleetError("alias is required for fleet_ssh exec")
                if not isinstance(command, str) or not command.strip():
                    raise FleetError("command is required for fleet_ssh exec")
                no_cd = flag(params.get("no_cd", False), "no_cd")
                forward = flag(
                    params.get("forward_credentials", False), "forward_credentials"
                )
                timeout_sec = _parse_timeout(params.get("timeout_sec"))
                argv, env, data, forwarded = await asyncio.to_thread(
                    _prepare_exec, scope, alias.strip(), command, no_cd, forward
                )
                output = await _run_process(argv, env, data, timeout_sec)
                result = await asyncio.to_thread(
                    _result, scope, alias.strip(), forwarded, output
                )
                exit_code = result["exit_code"]
                return ToolResult(
                    output=json.dumps(result, ensure_ascii=False, allow_nan=False),
                    exit_code=exit_code if isinstance(exit_code, int) else 1,
                )
            raise FleetError("Invalid fleet_ssh action")
        except FleetError as exc:
            return ToolResult(error=str(exc))
        except Exception:  # noqa: BLE001 - Never return raw internal exceptions to the agent.
            return ToolResult(error="Could not complete Fleet SSH action")
