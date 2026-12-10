# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Stdio MCP Server for the Pharmakon Discovery Engine (`pkde-engine`).

Exposes the 8 portable tool bridge functions as MCP tools for any MCP-compatible
agent harness:
- ``pkde_bootstrap_session``
- ``pkde_exec``
- ``pkde_dispatch_workorder``
- ``pkde_dispatch_cohort``
- ``pkde_manage_cohort``
- ``pkde_log_agent_message``
- ``pkde_validate_and_gate``
- ``pkde_render_dashboard``
"""

from __future__ import annotations

import inspect
import json
import sys
from typing import Any, Callable

try:
    from mcp.types import ToolAnnotations
    try:
        from mcp.server.mcpserver import MCPServer
    except ImportError:
        from mcp.server.fastmcp import FastMCP as MCPServer  # type: ignore[no-redef]
except ImportError:  # pragma: no cover

    class ToolAnnotations:  # type: ignore[no-redef]
        def __init__(self, **kwargs: Any) -> None:
            self.__dict__.update(kwargs)

    class MCPServer:  # type: ignore[no-redef]
        """Zero-dependency stdlib JSON-RPC 2.0 stdio MCP server fallback."""

        def __init__(self, name: str, instructions: str = "") -> None:
            self.name = name
            self.instructions = instructions
            self._tools: dict[str, tuple[Callable[..., Any], dict[str, Any], set[str]]] = {}

        def tool(self, annotations: Any = None) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
            def _decorator(fn: Callable[..., Any]) -> Callable[..., Any]:
                sig = inspect.signature(fn)
                props: dict[str, Any] = {}
                required: list[str] = []
                nullable_keys: set[str] = set()
                for p_name, param in sig.parameters.items():
                    ann = str(param.annotation)
                    parts = [part.strip() for part in ann.split("|") if part.strip()]
                    if "None" in parts:
                        nullable_keys.add(p_name)
                    non_none = [part for part in parts if part != "None"]
                    json_types: list[str] = []
                    for part in non_none:
                        if part.startswith(("list", "List")):
                            t = "array"
                        elif part.startswith(("dict", "Dict")):
                            t = "object"
                        elif part.startswith("int"):
                            t = "integer"
                        elif part.startswith("bool"):
                            t = "boolean"
                        else:
                            t = "string"
                        if t not in json_types:
                            json_types.append(t)
                    if not json_types:
                        json_types = ["string"]
                    props[p_name] = {"type": json_types[0] if len(json_types) == 1 else json_types}
                    if param.default is inspect.Parameter.empty:
                        required.append(p_name)
                schema: dict[str, Any] = {
                    "name": fn.__name__,
                    "description": (inspect.getdoc(fn) or "").strip(),
                    "inputSchema": {
                        "type": "object",
                        "properties": props,
                        "required": required,
                    },
                }
                if annotations is not None:
                    if hasattr(annotations, "model_dump"):
                        ann_dict = annotations.model_dump(by_alias=True, exclude_none=True)
                    elif isinstance(annotations, dict):
                        ann_dict = {k: v for k, v in annotations.items() if v is not None}
                    else:
                        ann_dict = {k: v for k, v in vars(annotations).items() if v is not None}
                    if ann_dict:
                        schema["annotations"] = ann_dict
                self._tools[fn.__name__] = (fn, schema, nullable_keys)
                return fn

            return _decorator

        def handle_jsonrpc_message(self, msg: Any) -> dict[str, Any] | None:
            if not isinstance(msg, dict):
                return {
                    "jsonrpc": "2.0",
                    "id": None,
                    "error": {"code": -32600, "message": "Invalid Request: message must be a JSON object"},
                }
            msg_id = msg.get("id")
            method = msg.get("method")
            if not isinstance(method, str) or not method:
                if msg_id is None:
                    return None
                return {
                    "jsonrpc": "2.0",
                    "id": msg_id,
                    "error": {"code": -32600, "message": "Invalid Request: method must be a non-empty string"},
                }
            if msg_id is None or method.startswith("notifications/"):
                return None
            raw_params = msg.get("params")
            if raw_params is None:
                params: dict[str, Any] = {}
            elif isinstance(raw_params, dict):
                params = raw_params
            else:
                return {
                    "jsonrpc": "2.0",
                    "id": msg_id,
                    "error": {"code": -32602, "message": "Invalid params: params must be a JSON object"},
                }
            if method == "initialize":
                return {
                    "jsonrpc": "2.0",
                    "id": msg_id,
                    "result": {
                        "protocolVersion": params.get("protocolVersion", "2024-11-05"),
                        "capabilities": {"tools": {}},
                        "serverInfo": {"name": self.name, "version": "0.3.0"},
                        "instructions": self.instructions,
                    },
                }
            if method == "ping":
                return {"jsonrpc": "2.0", "id": msg_id, "result": {}}
            if method == "tools/list":
                return {
                    "jsonrpc": "2.0",
                    "id": msg_id,
                    "result": {"tools": [schema for _, schema, _ in self._tools.values()]},
                }
            if method == "tools/call":
                t_name = params.get("name", "")
                if not isinstance(t_name, str) or not t_name:
                    return {
                        "jsonrpc": "2.0",
                        "id": msg_id,
                        "error": {"code": -32602, "message": "Invalid params: tool name must be a non-empty string"},
                    }
                t_args = params.get("arguments")
                if t_args is None:
                    t_args = {}
                if not isinstance(t_args, dict):
                    return {
                        "jsonrpc": "2.0",
                        "id": msg_id,
                        "error": {"code": -32602, "message": "Invalid params: arguments must be a JSON object"},
                    }
                if t_name not in self._tools:
                    return {
                        "jsonrpc": "2.0",
                        "id": msg_id,
                        "error": {"code": -32601, "message": f"Unknown tool: {t_name}"},
                    }
                fn, schema, nullable_keys = self._tools[t_name]
                input_schema = schema.get("inputSchema") or {}
                allowed_props: dict[str, Any] = input_schema.get("properties") or {}
                required_props: list[str] = input_schema.get("required") or []
                unknown_keys = sorted(k for k in t_args if k not in allowed_props)
                if unknown_keys:
                    return {
                        "jsonrpc": "2.0",
                        "id": msg_id,
                        "error": {
                            "code": -32602,
                            "message": f"Invalid params: unexpected argument(s): {', '.join(unknown_keys)}",
                        },
                    }
                missing_keys = [k for k in required_props if k not in t_args]
                if missing_keys:
                    return {
                        "jsonrpc": "2.0",
                        "id": msg_id,
                        "error": {
                            "code": -32602,
                            "message": f"Invalid params: missing required argument(s): {', '.join(missing_keys)}",
                        },
                    }
                for arg_k, arg_v in t_args.items():
                    if arg_v is None:
                        if arg_k in required_props or arg_k not in nullable_keys:
                            return {
                                "jsonrpc": "2.0",
                                "id": msg_id,
                                "error": {
                                    "code": -32602,
                                    "message": f"Invalid params: argument {arg_k!r} cannot be null",
                                },
                            }
                        continue
                    expected_t = (allowed_props.get(arg_k) or {}).get("type")
                    allowed_types = (
                        expected_t
                        if isinstance(expected_t, list)
                        else ([expected_t] if expected_t is not None else [])
                    )
                    type_ok = not allowed_types or any(
                        (t == "string" and isinstance(arg_v, str))
                        or (t == "integer" and isinstance(arg_v, int) and not isinstance(arg_v, bool))
                        or (t == "boolean" and isinstance(arg_v, bool))
                        or (t == "array" and isinstance(arg_v, list))
                        or (t == "object" and isinstance(arg_v, dict))
                        for t in allowed_types
                    )
                    if not type_ok:
                        return {
                            "jsonrpc": "2.0",
                            "id": msg_id,
                            "error": {
                                "code": -32602,
                                "message": f"Invalid params: argument {arg_k!r} must have type {expected_t}",
                            },
                        }
                try:
                    res = fn(**t_args)
                    return {
                        "jsonrpc": "2.0",
                        "id": msg_id,
                        "result": {
                            "content": [{"type": "text", "text": json.dumps(res)}],
                            "isError": False,
                        },
                    }
                except Exception as exc:
                    return {
                        "jsonrpc": "2.0",
                        "id": msg_id,
                        "result": {
                            "content": [{"type": "text", "text": json.dumps({"ok": False, "error": str(exc)})}],
                            "isError": True,
                        },
                    }
            return {
                "jsonrpc": "2.0",
                "id": msg_id,
                "error": {"code": -32601, "message": f"Method not found: {method}"},
            }

        def run(self) -> None:
            for raw_line in sys.stdin:
                line = raw_line.strip()
                if not line:
                    continue
                try:
                    msg = json.loads(line)
                except ValueError:
                    err_resp = {
                        "jsonrpc": "2.0",
                        "id": None,
                        "error": {"code": -32700, "message": "Parse error"},
                    }
                    sys.stdout.write(json.dumps(err_resp) + "\n")
                    sys.stdout.flush()
                    continue
                resp = self.handle_jsonrpc_message(msg)
                if resp is not None:
                    sys.stdout.write(json.dumps(resp) + "\n")
                    sys.stdout.flush()


from .tool_bridge import (
    pkde_bootstrap_session as _bootstrap_session,
    pkde_dispatch_cohort as _dispatch_cohort,
    pkde_dispatch_workorder as _dispatch_workorder,
    pkde_exec as _exec,
    pkde_log_agent_message as _log_agent_message,
    pkde_manage_cohort as _manage_cohort,
    pkde_render_dashboard as _render_dashboard,
    pkde_validate_and_gate as _validate_and_gate,
)

mcp = MCPServer(
    "pkde-engine",
    instructions=(
        "Pharmakon Discovery Engine (PkDE) MCP server providing live session bootstrap "
        "(pkde_bootstrap_session), two-phase scientific CLI execution (pkde_exec), "
        "single and multi-persona cohort work-order dispatch (pkde_dispatch_workorder, "
        "pkde_dispatch_cohort), multi-subagent lifecycle management (pkde_manage_cohort), "
        "inter-agent communication logging (pkde_log_agent_message), 10-check mechanical "
        "validation gating (pkde_validate_and_gate), and the unified interactive "
        "scientific dashboard builder (pkde_render_dashboard)."
    ),
)


@mcp.tool(
    annotations=ToolAnnotations(
        readOnlyHint=False,
        destructiveHint=False,
        idempotentHint=False,
        openWorldHint=False,
    )
)
def pkde_bootstrap_session(
    prompt: str,
    program_name: str | None = None,
    stage: int | None = None,
    project_dir: str | None = None,
    host: str | None = None,
    port: int = 8765,
    start_server: bool = True,
    fresh: bool = False,
    target: str | None = None,
    indication: str | None = None,
    modality: str | None = None,
) -> dict[str, Any]:
    """Initialize a live PkDE discovery session from the user's prompt (optionally recording target, indication, and modality), record the active workspace, build the initial dashboard, and start the non-blocking live server on 127.0.0.1:8765 (override with host or PKDE_DASHBOARD_HOST). `fresh=True` clears prior raw/findings/control state in the workspace."""
    return _bootstrap_session(
        prompt=prompt,
        program_name=program_name,
        stage=stage,
        project_dir=project_dir,
        host=host,
        port=port,
        start_server=start_server,
        fresh=fresh,
        target=target,
        indication=indication,
        modality=modality,
    )


@mcp.tool(
    annotations=ToolAnnotations(
        readOnlyHint=False,
        destructiveHint=True,
        idempotentHint=False,
        openWorldHint=True,
    )
)
def pkde_exec(
    command: str,
    project_dir: str | None = None,
    auto_refresh_dashboard: bool = True,
    work_order_id: str | None = None,
    agent_role: str | None = None,
    run_id: str | None = None,
    agent_slug: str | None = None,
) -> dict[str, Any]:
    """Execute any `pkde` CLI command (e.g., 'doctor --json', 'genetics fetch TP53 --json', 'genetics analyze TP53 --json') with optional concurrent subagent attribution (`work_order_id`, `agent_role`, `run_id`, `agent_slug`) and return structured JSON output."""
    return _exec(
        command=command,
        project_dir=project_dir,
        auto_refresh_dashboard=auto_refresh_dashboard,
        work_order_id=work_order_id,
        agent_role=agent_role,
        run_id=run_id,
        agent_slug=agent_slug,
    )


@mcp.tool(
    annotations=ToolAnnotations(
        readOnlyHint=False,
        destructiveHint=False,
        idempotentHint=False,
        openWorldHint=False,
    )
)
def pkde_dispatch_workorder(
    spec: dict[str, Any],
    project_dir: str | None = None,
) -> dict[str, Any]:
    """Automate the 4-step Work Order intake ceremony: create and commit work order, freeze context snapshot, acquire resource lease, create and start run, and return the specialist dispatch brief and `subagent_invocation`."""
    return _dispatch_workorder(spec=spec, project_dir=project_dir)


@mcp.tool(
    annotations=ToolAnnotations(
        readOnlyHint=False,
        destructiveHint=False,
        idempotentHint=False,
        openWorldHint=False,
    )
)
def pkde_dispatch_cohort(
    specs: list[dict[str, Any]],
    project_dir: str | None = None,
) -> dict[str, Any]:
    """Dispatch multiple Work Orders across multiple specialist personas with dependency and resource-lease wave scheduling, returning Wave 1 `subagent_invocations` ready for `invoke_subagent(Subagents=...)`."""
    return _dispatch_cohort(specs=specs, project_dir=project_dir)


@mcp.tool(
    annotations=ToolAnnotations(
        readOnlyHint=False,
        destructiveHint=False,
        idempotentHint=False,
        openWorldHint=False,
    )
)
def pkde_manage_cohort(
    action: str = "status",
    work_order_ids: list[str] | str | None = None,
    subagent_bindings: dict[str, str] | str | None = None,
    project_dir: str | None = None,
    work_order_id: str | None = None,
    subagent_id: str | None = None,
    run_id: str | None = None,
) -> dict[str, Any]:
    """Manage a multi-persona cohort of Work Orders and subagents. `action` is one of `'status'`, `'bind_subagent'` (pass `work_order_id` + `subagent_id` [+ optional `run_id`], or `subagent_bindings` as a JSON object `{"WO-NNN": "<conversation_id>"}`), `'advance_wave'`, `'validate_cohort'`, or `'renew_lease'` (pass `work_order_id`)."""
    return _manage_cohort(
        action=action,
        work_order_ids=work_order_ids,
        subagent_bindings=subagent_bindings,
        project_dir=project_dir,
        work_order_id=work_order_id,
        subagent_id=subagent_id,
        run_id=run_id,
    )


@mcp.tool(
    annotations=ToolAnnotations(
        readOnlyHint=False,
        destructiveHint=False,
        idempotentHint=False,
        openWorldHint=False,
    )
)
def pkde_log_agent_message(
    from_agent: str,
    to_agent: str,
    summary: str,
    work_order_id: str | None = None,
    project_dir: str | None = None,
) -> dict[str, Any]:
    """Record an explicit inter-agent communication event in the PkDE control plane and refresh the live dashboard."""
    return _log_agent_message(
        from_agent=from_agent,
        to_agent=to_agent,
        summary=summary,
        work_order_id=work_order_id,
        project_dir=project_dir,
    )


@mcp.tool(
    annotations=ToolAnnotations(
        readOnlyHint=False,
        destructiveHint=False,
        idempotentHint=False,
        openWorldHint=False,
    )
)
def pkde_validate_and_gate(
    work_order_id: str,
    run_id: str | None = None,
    project_dir: str | None = None,
) -> dict[str, Any]:
    """Run the 10-check mechanical validation gate on a work order (`WO-NNN`, comma-separated IDs, or `'all'`) and return PASSED, CORRECTION_REQUIRED (up to 2 cycles), or DATA_INTEGRITY_FAILURE, automatically advancing any newly unblocked Wave 2+ work orders."""
    return _validate_and_gate(
        work_order_id=work_order_id,
        run_id=run_id,
        project_dir=project_dir,
    )


@mcp.tool(
    annotations=ToolAnnotations(
        readOnlyHint=False,
        destructiveHint=False,
        idempotentHint=True,
        openWorldHint=False,
    )
)
def pkde_render_dashboard(
    project_dir: str | None = None,
    output_path: str | None = None,
) -> dict[str, Any]:
    """Build and render the self-contained PkDE Interactive Scientific Dashboard (`dashboard.html`) with the multi-agent lineage graph and all 20 scientific studios (14 core viewers + 6 specialist studios)."""
    return _render_dashboard(
        project_dir=project_dir,
        output_path=output_path,
    )


def main() -> None:
    """Run the PkDE MCP Server over stdio."""
    mcp.run()


if __name__ == "__main__":
    main()
