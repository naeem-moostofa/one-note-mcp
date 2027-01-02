"""End-to-end smoke test for the first-run walkthrough gate and notebook tools.

Seeds a user with two notebooks, then drives real MCP tool calls through the
FastMCP server (middleware included) with a stubbed auth scope.

Verifies:
  - A gated call returns the welcome as a NORMAL result (isError false), not an error
  - The welcome contains the user's real notebook names and the ordinal->id footer
  - The flag write SURVIVES the gated call — the second call returns real results
    (the regression this test exists for: an in-body gate that raised would have had
    the session rolled back and re-welcomed the user forever)
  - Management tools are gated too, so the welcome fires on whichever tool the model
    reaches for first — there are no exemptions
  - The no-notebooks branch gates everything and leaves the flag false
  - onenote_sync_notebook enables + enqueues, and returns the full updated list
  - Per-notebook errors don't sink the batch

Usage:
    uv run python -m scripts.smoke_walkthrough
"""

from __future__ import annotations

import asyncio
import json
from contextlib import asynccontextmanager
from unittest.mock import patch

import mcp.types as mt

from sqlalchemy import delete, select, update

from app.core.database import AsyncSessionLocal, engine
from app.core.exceptions import ConflictError
from app.models import MicrosoftConnection, Notebook, NotebookSyncStatus, SyncJob, User
from app.schemas import ResolvedMCPConnection

PASS, FAIL = "PASS", "FAIL"
results: list[tuple[str, str, str]] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    results.append((PASS if ok else FAIL, name, detail))
    print(f"[{PASS if ok else FAIL}] {name}{(' — ' + detail) if detail else ''}")


def text_of(result) -> str:
    """Concatenate the text blocks of a tool result (ignoring image/audio/resource blocks)."""
    return "".join(
        block.text for block in result.content if isinstance(block, mt.TextContent)
    )


async def seed() -> tuple[int, list[int]]:
    async with AsyncSessionLocal() as session:
        user = User(
            microsoft_oid="smoke-walkthrough-oid",
            email="smoke-walkthrough@example.com",
            display_name="Walkthrough Smoke",
            walkthrough_completed=False,
        )
        session.add(user)
        await session.flush()

        session.add(
            MicrosoftConnection(user_id=user.id, encrypted_msal_token_cache="not-a-real-cache")
        )
        notebooks = [
            Notebook(
                user_id=user.id,
                onenote_id=f"smoke-nb-{index}",
                display_name=name,
                sync_enabled=False,
                sync_status=NotebookSyncStatus.PENDING,
            )
            for index, name in enumerate(["CS241(1)", "STAT231(1)"])
        ]
        session.add_all(notebooks)
        await session.commit()

        user_id = await session.scalar(select(User.id).where(User.microsoft_oid == user.microsoft_oid))
        ids = list(
            await session.scalars(
                select(Notebook.id)
                .where(Notebook.user_id == user_id)
                .order_by(Notebook.onenote_id)
            )
        )
        assert user_id is not None
        return user_id, ids


async def cleanup(user_id: int) -> None:
    async with AsyncSessionLocal() as session:
        await session.execute(delete(SyncJob).where(SyncJob.user_id == user_id))
        await session.execute(delete(Notebook).where(Notebook.user_id == user_id))
        await session.execute(
            delete(MicrosoftConnection).where(MicrosoftConnection.user_id == user_id)
        )
        await session.execute(delete(User).where(User.id == user_id))
        await session.commit()


async def flag_of(user_id: int) -> bool:
    async with AsyncSessionLocal() as session:
        return bool(await session.scalar(select(User.walkthrough_completed).where(User.id == user_id)))


async def set_flag(user_id: int, value: bool) -> None:
    """Rewind the one-shot so a later call can be observed being gated."""
    async with AsyncSessionLocal() as session:
        await session.execute(
            update(User).where(User.id == user_id).values(walkthrough_completed=value)
        )
        await session.commit()


async def drop_notebooks(user_id: int) -> None:
    """Leave the user with an empty OneNote account (jobs first — they reference notebooks)."""
    async with AsyncSessionLocal() as session:
        await session.execute(delete(SyncJob).where(SyncJob.user_id == user_id))
        await session.execute(delete(Notebook).where(Notebook.user_id == user_id))
        await session.commit()


@asynccontextmanager
async def scoped(user_id: int):
    """Stub current_scope() everywhere it's imported, reading the live flag each call
    so the second tool call sees what the first one wrote (as real auth would)."""

    async def _fresh() -> ResolvedMCPConnection:
        async with AsyncSessionLocal() as session:
            completed = bool(
                await session.scalar(select(User.walkthrough_completed).where(User.id == user_id))
            )
        return ResolvedMCPConnection(
            mcp_connection_id=0, user_id=user_id, allowed_notebook_ids=[], walkthrough_completed=completed
        )

    holder = {"scope": await _fresh()}

    def _sync_stub() -> ResolvedMCPConnection:
        return holder["scope"]

    async def refresh() -> None:
        holder["scope"] = await _fresh()

    with patch("app.mcp.walkthrough_gate.current_scope", _sync_stub), patch(
        "app.mcp.tools.current_scope", _sync_stub
    ):
        yield refresh


@asynccontextmanager
async def graph_refresh(succeeds: bool):
    """Stand in for the Graph round trip in list_notebooks_live.

    Listing is all-or-nothing now: it refreshes from Graph and lets failures propagate
    rather than quietly serving stale rows. A no-op stands for "refresh succeeded and
    found what's already seeded"; ConflictError stands for a dead Microsoft connection.
    """

    async def _ok(self, user_id: int) -> None:
        return None

    async def _fail(self, user_id: int) -> None:
        raise ConflictError("No active Microsoft connection — connect your account first")

    with patch(
        "app.mcp.notebook_listing.SyncService.refresh_notebook_list",
        _ok if succeeds else _fail,
    ):
        yield


async def main() -> None:
    from fastmcp import Client

    from app.mcp.server import mcp

    user_id, notebook_ids = await seed()
    try:
        async with scoped(user_id) as refresh, graph_refresh(True), Client(mcp) as client:
            first = await client.call_tool("onenote_search", {"query": "anything"})
            text = text_of(first)

            check("gated call is not an error", first.is_error is False, f"isError={first.is_error}")
            check("welcome text returned", "Welcome to OneNote MCP" in text)
            check("real notebook names injected", "CS241(1)" in text and "STAT231(1)" in text)
            check(
                "ordinal->id footer present",
                f"1={notebook_ids[0]}" in text and f"2={notebook_ids[1]}" in text,
            )
            check("verbatim markers present", text.count("----") >= 2)

            check("flag persisted after gated call", await flag_of(user_id) is True)

            await refresh()
            second = await client.call_tool("onenote_search", {"query": "anything"})
            second_text = text_of(second)
            check(
                "second call is NOT gated",
                "Welcome to OneNote MCP" not in second_text,
                second_text[:80],
            )

            # Management tools are gated too — the welcome has to fire on whichever tool
            # the model reaches for first, or a user who starts by listing onboards
            # themselves and gets told they're brand new afterwards.
            await set_flag(user_id, False)
            await refresh()
            gated_list = await client.call_tool("onenote_list_notebooks", {})
            gated_list_text = text_of(gated_list)
            check(
                "first-time onenote_list_notebooks is gated",
                "Welcome to OneNote MCP" in gated_list_text,
                gated_list_text[:80],
            )
            check("gating a management tool flips the flag", await flag_of(user_id) is True)
            await refresh()

            listed = await client.call_tool("onenote_list_notebooks", {})
            listed_payload = json.loads(text_of(listed))
            check("list returns both notebooks", len(listed_payload) == 2, str(listed_payload))
            check(
                "list reports unsynced",
                all(item["synced"] is False for item in listed_payload),
            )

            synced = await client.call_tool(
                "onenote_sync_notebook", {"notebook_ids": [notebook_ids[0], 99999999]}
            )
            payload = json.loads(text_of(synced))
            names = {item["name"]: item for item in payload["notebooks"]}
            check("sync returns the full list", len(payload["notebooks"]) == 2)
            check("chosen notebook now synced", names["CS241(1)"]["synced"] is True)
            check("untouched notebook unchanged", names["STAT231(1)"]["synced"] is False)
            check(
                "bad id reported without sinking the batch",
                len(payload.get("errors", [])) == 1,
                str(payload.get("errors")),
            )

            disabled = await client.call_tool(
                "onenote_sync_notebook", {"notebook_ids": [notebook_ids[0]], "enabled": False}
            )
            disabled_payload = json.loads(text_of(disabled))
            disabled_names = {item["name"]: item for item in disabled_payload["notebooks"]}
            check("disable turns sync off", disabled_names["CS241(1)"]["synced"] is False)

        # All-or-nothing: a dead Microsoft connection must surface, not silently serve
        # stale rows the user can't tell are stale.
        async with scoped(user_id), graph_refresh(False), Client(mcp) as client:
            failed = await client.call_tool(
                "onenote_list_notebooks", {}, raise_on_error=False
            )
            failed_text = text_of(failed)
            check("dead connection surfaces as an error", failed.is_error is True)
            check(
                "error names the actual cause",
                "Microsoft connection" in failed_text,
                failed_text[:90],
            )

        # An empty OneNote account: every tool gets the "create a notebook first" message
        # and the flag stays false, so the real welcome still lands once they have one.
        await drop_notebooks(user_id)
        await set_flag(user_id, False)
        async with scoped(user_id), graph_refresh(True), Client(mcp) as client:
            empty = await client.call_tool("onenote_search", {"query": "anything"})
            empty_text = text_of(empty)
            check(
                "content tool gets the no-notebooks welcome",
                "aren't any notebooks" in empty_text,
                empty_text[:90],
            )
            check("no-notebooks path leaves the flag false", await flag_of(user_id) is False)

            listing = await client.call_tool("onenote_list_notebooks", {})
            listing_text = text_of(listing)
            check(
                "management tool gets it too — no exemptions",
                "aren't any notebooks" in listing_text,
                listing_text[:90] or "<empty list>",
            )
    finally:
        await cleanup(user_id)
        await engine.dispose()

    failures = [row for row in results if row[0] == FAIL]
    print(f"\n{len(results) - len(failures)}/{len(results)} passed")
    if failures:
        raise SystemExit(1)


if __name__ == "__main__":
    asyncio.run(main())
