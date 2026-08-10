"""Notebook listing for the MCP layer, refreshed from Microsoft on every call.

A user who signs in through the WorkOS bridge gets a `users` row and a
`microsoft_connections` row but no notebooks — `complete_login_user` never runs
discovery (`app/services/auth_service.py`). The dashboard papers over that with
`POST /api/notebooks/refresh`; nothing on the MCP path did, so the first
`onenote_list_notebooks` (and the first-run walkthrough that depends on it) would
hand back an empty list to a user who plainly has notebooks.

Both callers come through here, and this refreshes unconditionally: the caller is
answering "what notebooks do I have?", so the answer should be current, and a notebook
list is one Graph call. Refresh failures propagate as `ConflictError` exactly like
`POST /api/notebooks/refresh` — a dead Microsoft connection is the one failure the user
can act on, so surfacing "reconnect your account" beats quietly showing a stale list
they can't tell is stale.

See plans/mcp-notebook-management-tools.md.
"""

from __future__ import annotations

from sqlalchemy.ext.asyncio import AsyncSession

from app.clients.graph_client import GraphClient
from app.clients.msal_client import get_msal_client
from app.schemas import NotebookSummary
from app.services.notebook_service import NotebookService
from app.services.sync_service import SyncService


async def list_notebooks_live(user_id: int, session: AsyncSession) -> list[NotebookSummary]:
    """Refresh the user's notebook list from Graph, then return it.

    Raises `ConflictError` if the Microsoft connection is missing or expired — the same
    error, with the same message, that the web refresh endpoint raises.
    """
    # A throwaway client rather than the one the routers share on app.state: this path
    # makes a single Graph call, so the split rate-limit budget doesn't matter yet —
    # revisit with plans/per-user-rate-limit-rework.md. `async with` is required:
    # GraphClient owns an httpx.AsyncClient, and dropping one unclosed leaks its pool.
    async with GraphClient() as graph_client:
        sync_service = SyncService(session, graph_client, get_msal_client())
        await sync_service.refresh_notebook_list(user_id)

    await session.commit()
    return await NotebookService(session).list_summaries(user_id)
