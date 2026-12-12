from __future__ import annotations

import json

from kohakuterrarium.modules.tool.base import (
    BaseTool,
    ExecutionMode,
    ToolContext,
    ToolResult,
)
from kohakuterrarium.terrarium.creature.host_resources import host_resources_allowed

from .colab_manager import GPU_OPTIONS, colab_state, manager
from .models import FleetError, scope_for


class FleetColabTool(BaseTool):
    @property
    def tool_name(self) -> str:
        return "fleet_colab"

    @property
    def description(self) -> str:
        return "Inspect Colab leases, acquire a GPU or adopt a listed runtime, execute commands, and release or detach."

    needs_context = True
    network_hosts: tuple[str, ...] = (
        "colab.research.google.com",
        "colaboratory.googleapis.com",
        "accounts.google.com",
    )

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
                    "enum": ["status", "acquire", "adopt", "exec", "release"],
                },
                "gpu": {
                    "type": "string",
                    "enum": list(GPU_OPTIONS),
                    "default": GPU_OPTIONS[0],
                },
                "high_mem": {"type": "boolean", "default": False},
                "endpoint": {"type": "string", "pattern": r"^[A-Za-z0-9_-]{1,160}$"},
                "detach_only": {"type": "boolean", "default": False},
                "alias": {"type": "string"},
                "lease_id": {"type": "string"},
                "max_retries": {
                    "type": "integer",
                    "minimum": 0,
                    "maximum": 5,
                    "default": 2,
                },
                "command": {"type": "string", "maxLength": 32768},
                "timeout_sec": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": 3600,
                    "default": 300,
                },
                "forward_credentials": {
                    "type": "boolean",
                    "description": "Forward opted-in Fleet variables for this command (default false).",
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
                    "Colab requires an unsandboxed host-authorized caller", 403
                )
            scope = scope_for(None, False, None)
            if scope.multi_user:
                raise FleetError("Fleet Colab is disabled in multi-user mode", 403)
            params = {k: v for k, v in args.items() if k != "_tool_call_id"}
            action = params.pop("action", None)
            if action == "status" and not params:
                result = colab_state(scope)
                if result["auth_state"] == "authenticated" and result["quota"]["stale"]:
                    try:
                        result = await manager(scope).action("refresh_status", {}, True)
                    except FleetError as exc:
                        result = colab_state(scope)
                        result["last_error"] = str(exc)
                        result["quota"]["stale"] = True
            elif action in ("acquire", "adopt", "exec", "release"):
                result = await manager(scope).action(action, params, True)
            else:
                raise FleetError("Invalid Fleet Colab action or parameters")
            return ToolResult(
                output=json.dumps(result, ensure_ascii=False, allow_nan=False),
                exit_code=result["exit_code"] if action == "exec" else 0,
            )
        except FleetError as exc:
            return ToolResult(error=str(exc))
        except Exception:  # noqa: BLE001 - Never return provider exceptions to the agent.
            return ToolResult(error="Could not complete Fleet Colab action")
