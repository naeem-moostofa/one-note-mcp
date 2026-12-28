"""One structured log event for each authenticated MCP tool call."""

from __future__ import annotations

import json
import time
from typing import Any

import mcp.types as mt
from fastmcp.server.middleware import CallNext, Middleware, MiddlewareContext
from fastmcp.tools.base import ToolResult


def _json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), default=str)


def _emit(event: dict[str, Any], level: str) -> None:
    """Emit metadata only. Tool arguments, returned notes and exceptions are private."""
    try:
        print(_json({"message": "MCP tool call", "level": level, **event}), flush=True)
    except Exception:
        # Observability must never break a tool call.
        try:
            print(
                '{"message":"Failed to emit MCP tool-call log",'
                '"level":"error","event":"mcp_tool_call_logging_error"}',
                flush=True,
            )
        except Exception:
            pass


def _semantic_result(result: ToolResult) -> Any:
    """Count structured results without double-counting the MCP text copy."""
    structured = result.structured_content
    if structured is not None:
        if set(structured) == {"result"}:
            return structured["result"]
        return structured
    return [block.model_dump(mode="json", by_alias=True) for block in result.content]


class MCPToolCallLoggingMiddleware(Middleware):
    async def on_call_tool(
        self,
        context: MiddlewareContext[mt.CallToolRequestParams],
        call_next: CallNext[mt.CallToolRequestParams, ToolResult],
    ) -> ToolResult:
        started_at = time.perf_counter()

        event: dict[str, Any] = {
            "event": "mcp_tool_call",
            "timestamp": context.timestamp.isoformat().replace("+00:00", "Z"),
            "tool": context.message.name,
            "request_bytes": len(_json(context.message.arguments or {}).encode("utf-8")),
        }

        try:
            result = await call_next(context)
        except Exception as error:
            event.update(
                status="error",
                duration_ms=round((time.perf_counter() - started_at) * 1000, 2),
                error_type=type(error).__name__,
            )
            _emit(event, "error")
            raise

        try:
            semantic_result = _semantic_result(result)
            wire_json = _json(result.model_dump(mode="json", by_alias=True))

            event.update(
                status="success",
                duration_ms=round((time.perf_counter() - started_at) * 1000, 2),
                response_chars=len(wire_json),
                response_bytes=len(wire_json.encode("utf-8")),
                result_count=(
                    len(semantic_result)
                    if isinstance(semantic_result, list)
                    else int(semantic_result is not None)
                ),
            )
            _emit(event, "info")
        except Exception:
            _emit(
                {
                    "event": "mcp_tool_call_logging_error",
                    "tool": context.message.name,
                },
                "error",
            )

        return result
