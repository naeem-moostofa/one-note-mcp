"""Middleware that shows first-time users the walkthrough instead of running a tool.

Middleware rather than a check inside each tool, for three reasons:

  - Fail-closed. It gates everything *except* a named exempt set, so a content tool
    added later is protected by default. A per-tool decorator is fail-open, and
    forgetting one is invisible in testing.
  - Tool bodies stay pure business logic, which is the stated design of
    `app/mcp/tools.py`. That module needs no gate code at all.
  - It runs outside `get_db_session`, so it owns its transaction. An in-body gate
    that wrote the flag and then raised would have the dependency's rollback discard
    the write (`app/mcp/deps.py`), and the user would be re-welcomed forever.

It short-circuits by returning a ToolResult without calling `call_next`, so the result
is a normal one — `isError` stays false. A ToolError would render as a failed tool call
in client UIs, and a welcome banner should not look like a crash.

See plans/mcp-notebook-management-tools.md.
"""

from __future__ import annotations

import mcp.types as mt
from fastmcp.server.middleware import CallNext, Middleware, MiddlewareContext
from fastmcp.tools.base import ToolResult

from app.core.database import AsyncSessionLocal
from app.mcp.auth import current_scope
from app.mcp.notebook_listing import list_notebooks_live
from app.mcp.onboarding import NO_NOTEBOOKS_MESSAGE, gate_message, mark_walkthrough_complete

# The walkthrough tells the user to reach for these, so gating them would break the very
# flow the message sets up. Everything else is gated.
EXEMPT_TOOLS = frozenset({"onenote_list_notebooks", "onenote_sync_notebook"})


class WalkthroughGate(Middleware):
    async def on_call_tool(
        self,
        context: MiddlewareContext[mt.CallToolRequestParams],
        call_next: CallNext[mt.CallToolRequestParams, ToolResult],
    ) -> ToolResult:
        scope = current_scope()
        if context.message.name in EXEMPT_TOOLS or scope.walkthrough_completed:
            return await call_next(context)

        # Reached at most once per user: the flag flips below, and every later call
        # reads it straight from the auth claims with no query at all.
        async with AsyncSessionLocal() as session:
            try:
                # Refresh from Graph — a brand-new user has no notebooks stored yet, and
                # "ask me again in a moment" is a round trip they'd always say yes to.
                # A dead Microsoft connection raises out of here, which is what we want:
                # "reconnect your account" is more useful than an empty welcome.
                notebooks = await list_notebooks_live(scope.user_id, session)
                if not notebooks:
                    # Couldn't show a list, so this doesn't count as the walkthrough.
                    # Leave the flag false and let them see the real welcome next time.
                    return ToolResult(content=NO_NOTEBOOKS_MESSAGE)
                await mark_walkthrough_complete(scope.user_id, session)
                await session.commit()
            except Exception:
                await session.rollback()
                raise

        return ToolResult(content=gate_message(notebooks))
