"""Strict tool calls for the MCP server.

- Unknown arguments are refused with the list of valid names (and every inputSchema says
  `additionalProperties: false`). Before, a misspelled argument such as `conection` was dropped silently and
  the call ran against the default connection.
- A result with `status: error` (a hard failure: engine or config problem, bad arguments) is marked
  `isError: true`, as the MCP spec asks for tool execution errors. The structured result is unchanged.
  `block`, `fail`, `needs_rehearsal` and `needs_approval` are answers, not errors, and stay `isError: false`.
"""

from __future__ import annotations

import inspect
from typing import Any


def unknown_arguments(tool: Any, arguments: dict[str, Any] | None) -> tuple[list[str], list[str]]:
    """(unknown argument names, valid argument names) for a call to this tool."""
    valid = list((getattr(tool, "parameters", None) or {}).get("properties") or {})
    # Parameters the server fills itself (ctx, the approval probe and answer) are not in the schema. A client
    # that sends them anyway is ignored, as before: the server's own value always wins.
    try:
        server_filled = set(inspect.signature(tool.fn).parameters) - set(valid)
    except (TypeError, ValueError):  # pragma: no cover - a tool without an inspectable function
        server_filled = set()
    unknown = sorted(str(k) for k in (arguments or {}) if k not in valid and k not in server_filled)
    return unknown, valid


def unknown_arguments_result(name: str, unknown: list[str], valid: list[str]) -> dict[str, Any]:
    shown = ", ".join(u[:60] for u in unknown[:10]) + (" ..." if len(unknown) > 10 else "")
    names = ", ".join(valid) or "(none)"
    return {"status": "error",
            "error": f"Unknown argument(s) for {name}: {shown}. Valid arguments: {names}.",
            "valid_arguments": valid,
            "next_step": f"Call {name} again with only these arguments: {names}."}


def _mark_error(result: Any) -> Any:
    structured = getattr(result, "structured_content", None)
    if isinstance(structured, dict) and structured.get("status") == "error" and hasattr(result, "is_error"):
        result.is_error = True
    return result


def install(server: Any) -> None:
    """Close every inputSchema and check arguments before a tool runs. Call after every tool is registered."""
    manager = server._tool_manager
    for tool in manager.list_tools():
        if isinstance(getattr(tool, "parameters", None), dict):
            tool.parameters["additionalProperties"] = False
    original = server.call_tool

    async def call_tool(name: str, arguments: dict[str, Any], *rest: Any, **kwargs: Any) -> Any:
        tool = manager.get_tool(name)
        if tool is not None:
            unknown, valid = unknown_arguments(tool, arguments)
            if unknown:
                payload = unknown_arguments_result(name, unknown, valid)
                converted = tool.fn_metadata.convert_result(payload)
                if hasattr(converted, "is_error"):
                    return _mark_error(converted)
                from mcp.server.fastmcp.exceptions import ToolError  # pragma: no cover - mcp 1.x

                raise ToolError(payload["error"])  # pragma: no cover - mcp 1.x
        return _mark_error(await original(name, arguments, *rest, **kwargs))

    server.call_tool = call_tool
