"""
The OneNote MCP tools, registered against the FastMCP instance in `app.mcp.server`.

Two content tools (`onenote_search`, `onenote_expand_snippets`) and two management
tools (`onenote_list_notebooks`, `onenote_sync_notebook`).

Each tool receives:
  - `session: AsyncSession` injected via `Depends(get_db_session)` — opened,
    committed-or-rolled-back, and closed by FastMCP around the tool body.
  - The resolved MCP scope via `current_scope()`, which reads the verified
    `AccessToken` FastMCP stashed in the request context.

`output_schema=None` is deliberate on every tool: FastMCP otherwise emits every
result twice on the wire, once as a text block and once as structured content.
`readOnlyHint` is set on the three read-only tools and deliberately withheld from
`onenote_sync_notebook` — ChatGPT treats an unannotated tool as a write action needing
per-conversation confirmation, which is friction we want on sync and not on search.

Tool bodies are therefore just business logic: enforce scope, delegate to a
service, return the lean flat response shape. The first-run walkthrough gate is
*not* here — it lives in `app/mcp/walkthrough_gate.py` as middleware.

See `plans/mcp-toolset-redesign.md` and
`plans/mcp-notebook-management-tools.md`.
"""

from __future__ import annotations

from fastmcp.dependencies import Depends
from sqlalchemy.ext.asyncio import AsyncSession

from app.mcp.auth import current_scope
from app.mcp.deps import get_db_session
from app.mcp.notebook_listing import list_notebooks_live
from app.mcp.server import mcp
from app.models import NotebookSyncStatus
from app.schemas import NotebookSummary, NotebookSyncToolResult, SearchSnippet
from app.services.notebook_service import NotebookService
from app.services.search_service import SearchService


@mcp.tool(output_schema=None, annotations={"readOnlyHint": True})
async def onenote_search(
    query: str,
    notebook: str | None = None,
    section: str | None = None,
    session: AsyncSession = Depends(get_db_session),
) -> list[SearchSnippet]:
    """Searches the user's OneNote notes and returns many short snippets, ranked best-first.

    Snippets are deliberately short — long enough to judge which are relevant, not to answer from. Read them, pick the ones that look relevant, and call `onenote_expand_snippets` with their `snippet_id`s to get the surrounding context.

    Do not re-search to get more detail on a page you already found — expand instead. One search is usually enough.

    Searches every notebook the user has enabled by default. Note content mixes typed text with best-effort OCR of handwriting and images, so expect recognition errors; search tolerates them via fuzzy matching.

    Parameters:
    - query (str, required): natural content words, plus any notebook, section or page names you know. A query term matching a page's "Notebook > Section > Page" breadcrumb ranks that page higher, so "STAT231 Chapter 4 confidence interval" beats a bare "confidence interval" when you know where to look. Always include the content words: names only re-rank pages that the content words already found, so a bare "Tutorial 4" with no subject matter alongside it will not locate that page. Names match loosely — spacing, abbreviations and small misspellings are tolerated ("STAT 231" and "Ch" both land) — but digits must be exact, since "Chapter 4" and "Chapter 5" are told apart by the number alone. Supports phrase quoting (`"exact phrase"`) and exclusion (`-term`). Common filler words are ignored.
    - notebook (str, optional): hard filter — drops every notebook whose name does not contain this, e.g. "CS241". Naming the notebook in `query` instead only boosts it, which is the better choice when you are not certain the answer lives there.
    - section (str, optional): hard filter on section name, e.g. "Week 3". Same trade-off as `notebook`.

    Each snippet carries a `page` breadcrumb ("Notebook > Section > Page"). `stale: true` means that page is mid-sync and its content may be incomplete.
    """
    scope = current_scope()
    snippets = await SearchService(session).search(
        query=query,
        notebook_ids=scope.allowed_notebook_ids,
        notebook=notebook,
        section=section,
    )
    if snippets:
        return snippets

    # Only reached when the search already found nothing — searching is never gated on
    # sync state. A user who just finished the walkthrough searches before their first
    # sync lands, and a bare empty list reads as "the server is broken".
    syncing = [
        notebook_summary.name
        for notebook_summary in await NotebookService(session).list_summaries(scope.user_id)
        if notebook_summary.status == NotebookSyncStatus.SYNCING
    ]
    if syncing:
        return [
            SearchSnippet(
                snippet_id="",
                page="",
                error=(
                    "No matches yet — these notebooks are still syncing and most of their "
                    f"pages are not searchable yet: {', '.join(syncing)}. Tell the user to "
                    "try again in a few minutes; do not report this as a failure."
                ),
            )
        ]
    return snippets


@mcp.tool(output_schema=None, annotations={"readOnlyHint": True})
async def onenote_expand_snippets(
    snippet_ids: list[str],
    session: AsyncSession = Depends(get_db_session),
) -> list[SearchSnippet]:
    """Returns more surrounding context for snippets from a previous `onenote_search`.

    Pass the `snippet_id`s of the snippets you judged relevant — several at once in a single call. Each result comes back with more context and a fresh `snippet_id`, so you can expand the same snippet again if it is still not enough.

    Expand rather than re-searching when you have already found the right page.

    Parameters:
    - snippet_ids (list[str], required): `snippet_id` values from `onenote_search` or from an earlier expansion.

    You may get back fewer snippets than you asked for: when two snippets from one page grow into each other, they are returned as one merged snippet rather than twice over. Match results to pages by their `page` breadcrumb, not by position.

    A snippet whose page changed since your search comes back with `error` set instead of `text`; run `onenote_search` again to get fresh ids. So does one that did not fit the response budget — expand fewer at a time.
    """
    scope = current_scope()
    return await SearchService(session).expand_snippets(
        snippet_ids=snippet_ids,
        allowed_notebook_ids=scope.allowed_notebook_ids,
    )


@mcp.tool(output_schema=None, annotations={"readOnlyHint": True})
async def onenote_list_notebooks(
    session: AsyncSession = Depends(get_db_session),
) -> list[NotebookSummary]:
    """Lists the user's OneNote notebooks and whether each one is synced.

    Only call this tool when the user explicitly asks to see, choose, or sync their notebooks. Never call it to answer a question about note content — `onenote_search` already searches every notebook the user has synced, so listing them first is not a prerequisite for answering anything.

    Each notebook has an `id` (pass these to `onenote_sync_notebook`), a `name`, `synced`
    (whether `onenote_search` can see it at all), and a `status`: PENDING, SYNCING, FRESH,
    or FAILED. A notebook with `synced: false` is invisible to search until it is synced.

    Also the way to check sync progress — call it again and watch `status` move from
    SYNCING to FRESH.
    """
    scope = current_scope()
    return await list_notebooks_live(scope.user_id, session)


@mcp.tool(output_schema=None)
async def onenote_sync_notebook(
    notebook_ids: list[int],
    enabled: bool = True,
    session: AsyncSession = Depends(get_db_session),
) -> NotebookSyncToolResult:
    """Makes notebooks searchable, or stops syncing them. Changes what the user can search.

    Only call this tool when the user explicitly asks to sync, add, or remove notebooks. Never call it to answer a question about note content.

    Parameters:
    - notebook_ids (list[int], required): ids from `onenote_list_notebooks`. Pass every
      notebook the user chose in one call rather than calling once per notebook.
    - enabled (bool, default true): true syncs these notebooks and makes them searchable.
      False stops syncing them and removes them from search — the notes are not deleted
      from OneNote, they just stop being searchable here.

    Syncing runs in the background and takes a few minutes per notebook, so results will
    not be searchable the moment this returns. Tell the user that rather than immediately
    searching and reporting no results.

    Returns the full notebook list with updated statuses, so there is no need to call
    `onenote_list_notebooks` afterwards. Any notebooks that could not be changed are
    reported in `errors` — the rest still applied.
    """
    scope = current_scope()
    notebooks, errors = await NotebookService(session).set_sync_and_enqueue(
        user_id=scope.user_id,
        notebook_ids=notebook_ids,
        enabled=enabled,
    )
    return NotebookSyncToolResult(notebooks=notebooks, errors=errors)
