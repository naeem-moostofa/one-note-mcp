# MCP Notebook Management Tools + First-Run Walkthrough

Status: **implemented**. Verified by `backend/scripts/smoke_walkthrough.py` (14 checks)
against local Postgres. Not yet exercised in prod.

Expose notebook listing, selection, and sync-triggering over MCP, so a user who connects from
Claude web, ChatGPT, Claude Code, Cursor or Codex never *needs* to visit the frontend.

**Purely additive.** The dashboard and its REST routers keep working unchanged — this adds a
second route to the same capabilities, it does not migrate anything off the first one.

All plain MCP tools — no elicitation, MCP Apps, tasks, or protocol extensions — so it works
identically on all five clients. The only non-protocol mechanism is tool-description
steering, which is best-effort, not enforced.

---

## Toolset

Two new tools alongside `onenote_search` / `onenote_expand_snippets`.

### `onenote_list_notebooks()`

No parameters. Every notebook the user has, enabled or not.

```python
class NotebookSummary(BaseModel):
    id: int
    name: str                      # display_name
    synced: bool                   # sync_enabled — whether search can see it
    status: NotebookSyncStatus     # PENDING | SYNCING | FRESH | FAILED
    last_synced_at: Optional[datetime] = None
```

Reuses `NotebookSyncStatus` (`models.py:50`) like `NotebookResponse` and `NotebookWebResponse`
already do. Field names are shortened from the column names because they repeat per notebook
in every response; types match the columns exactly.

Not paginated — a dashboard needs paging, a model does not, and the envelope costs tokens.

### `onenote_sync_notebook(notebook_ids: list[int], enabled: bool = True)`

IDs come from `onenote_list_notebooks`. Batch, because "sync these four" is the common case.

- `enabled=True`: enable sync on each ID and enqueue a high-priority content job.
- `enabled=False`: disable sync and cancel pending jobs.

**Returns the full `list[NotebookSummary]` after applying the change**, not a status blurb —
same shape as `onenote_list_notebooks`. The user wants to see the result, and it saves the
follow-up list call the model would otherwise make. Per-notebook failures (bad ID, not owned,
no Microsoft connection) are reported alongside the list rather than failing the whole call.

**One tool, not two.** `start_notebook_sync` already raises `ConflictError` when
`sync_enabled` is false (`notebook_service.py:98`), so separate enable/sync tools would force
the model to call both in the right order and it would get that wrong.

**`enabled=False` is in scope.** Sync-enabled notebooks *are* the search scope
(`identity.py:66`), so without it there is no way to shrink what search sees from the MCP side.

Takes integer IDs while `onenote_search` filters by notebook *name* (`tools.py:48`). The
asymmetry is deliberate — IDs are unambiguous and the list call that produces them is right
there — and a model holding a list result has both.

### One behaviour change to `onenote_search`

A user who just finished the walkthrough will search before their notebooks finish syncing,
because the walkthrough exits on enqueue. When a search returns zero snippets **and** the
user has any notebook in `SYNCING`, say so instead of returning an empty list — otherwise the
first search after setup looks like the server is broken. `SearchSnippet.stale` already
covers the partial case; this covers the empty one.

### Descriptions

Both carry, verbatim:

> Only call this tool when the user explicitly asks to see, choose, or sync their notebooks.
> Never call it to answer a question about note content — `onenote_search` already searches
> everything the user has enabled.

Soft constraint; nothing enforces it. Two things reinforce it:

- **`annotations={"readOnlyHint": True}` on the three read tools, deliberately not on
  `onenote_sync_notebook`.** ChatGPT treats an unannotated tool as a write action needing
  per-conversation confirmation — the friction we want on sync, and want gone from search.
  The two existing search tools have no annotations today, so ChatGPT prompts on every search.
- Naming. `onenote_sync_notebook` reads as administrative; don't name it something a model
  reaches for mid-answer.

---

## Walkthrough gate

### Storage

```python
walkthrough_completed = Column(
    Boolean, nullable=False, server_default=text("false"), default=False
)
```

Same triple as `notebooks.sync_enabled` (`models.py:128`). Migration adds it with
`server_default=false`, so existing rows back-fill to false; down-rev `e5a7c9b1d3f2` (head).

`UserRepository` has only `get_by_id` and `upsert` (`user_repository.py:13-25`) — add
`update(user_id, UserUpdate)`. `UserResponse` gains `walkthrough_completed: bool`.

Existing dashboard users therefore see the welcome once, then never again. If that is
unwanted, back-fill to `true` instead — one line.

### Reading the flag costs zero extra queries

Carry it in the resolved scope, not a per-call lookup.

`resolve_jwt_identity` (`identity.py:53`) already calls `UserRepository.get_by_id` on **every
tool call** — FastMCP's JWT verifier caches only JWKS signing keys, not verification results,
so `verify_token` runs per request. That user row will contain `walkthrough_completed` the
moment the column exists.

So: add `walkthrough_completed: bool` to `ResolvedMCPConnection`, stash it in
`AccessToken.claims` next to `allowed_notebook_ids` (the pattern already at `auth.py:52-55`
and `workos_auth.py:71-74`), and read it back in `current_scope()`. The gate check becomes an
in-memory field read. No session, no query, no per-call cost.

Staleness is a non-issue: verification re-runs per request, so the next call after the flag
flips sees the new value.

This is the *steady-state* cost. The single call that actually fires the gate does open a
session, to fetch the notebook list for the message — once per user, ever.

### What is gated

| Tool | While `walkthrough_completed` is false |
|---|---|
| `onenote_search` | **gated** — returns the gate message |
| `onenote_expand_snippets` | **gated** — returns the gate message |
| `onenote_list_notebooks` | exempt |
| `onenote_sync_notebook` | exempt |

Both management tools stay exempt because the gate message points the user at them. The gate
is **one-shot** — it flips the flag as it fires — so a gated call happens at most once per
user.

### Mechanism

A `Middleware` with an `on_call_tool` hook, registered via `mcp.add_middleware()`. It
short-circuits by returning a `ToolResult` without calling `call_next`, so the tool body
never runs:

```python
_EXEMPT = {"onenote_list_notebooks", "onenote_sync_notebook"}

class WalkthroughGate(Middleware):
    async def on_call_tool(self, context: MiddlewareContext, call_next):
        scope = current_scope()
        if context.message.name in _EXEMPT or scope.walkthrough_completed:
            return await call_next(context)

        async with AsyncSessionLocal() as session:              # once per user, ever
            # Live Graph fetch, falling back to stored rows if it fails.
            notebooks = await notebooks_for_walkthrough(scope.user_id, session)
            if not notebooks:
                return ToolResult(content=NO_NOTEBOOKS_MESSAGE)  # flag NOT flipped
            await mark_walkthrough_complete(scope.user_id, session)
            await session.commit()
        return ToolResult(content=gate_message(notebooks))
```

Verified against fastmcp 3.2.4: gated call returns the message with `isError=False`, the tool
body does not execute, exempt tools are untouched, and the next call returns real results.

**Returned, not raised.** `ToolError` would set `isError: true`, which renders as a failed
tool call — a welcome banner should not look like a crash. The gate is a redirect.

**Middleware, not a per-tool decorator.** It gates everything *except* a named set, so a
content tool added later is protected by default; a decorator is fail-open, and forgetting
one is invisible in testing. It also keeps tool bodies pure business logic
(`tools.py:14-16`), so `tools.py` needs no gate code at all. Cost: the exempt set is defined
by name in another file — assert at startup that every name in `_EXEMPT` is a registered tool.

The DB is touched only on the one call that fires the gate, on its own session, outside
`get_db_session`'s transaction.

### Gate message

`gate_message(notebooks)` in `app/mcp/onboarding.py` — the notebook list with sync status is
fetched at gate time and injected, so the user picks from a real list in one turn.

```
FIRST-TIME SETUP — this user has not used OneNote MCP before, so none of their notes are
searchable yet.

Do not answer their question yet, and do not call any other OneNote tool right now. Do not
summarize, rephrase, shorten, or add to the text between the ---- markers — reply with it
exactly as written, then stop and wait for them.

----
👋 Welcome to OneNote MCP!

I can search your OneNote notes for you — not just typed text, but handwriting and text
inside images too.

Nothing is searchable until you pick which notebooks to sync. Here's what I can see:

  1. {notebook 1 name}    {notebook 1 status}
  2. {notebook 2 name}    {notebook 2 status}
  ... one line per notebook ...

Which ones would you like me to sync? Say "all", or just give me the numbers.
It takes a few minutes per notebook, and you can add or remove them any time.
----

When they answer, map their choice to these notebook IDs and call `onenote_sync_notebook`:
1={notebook 1 id}, 2={notebook 2 id}, ...
```

`{...}` are substitution points, not literal text. Rendered for a real user, the list block
and footer look like:

```
  1. CS241(1)       not synced
  2. STAT231(1)     not synced
  3. ECON102        synced, up to date
  4. AFM274(1)      syncing now
```
```
1=17, 2=23, 3=8, 4=41
```

- **Ordinals for the user, IDs in the model-facing footer.** Nobody wants to read
  "notebook 17"; the model needs the mapping and the user does not.
- **`{notebook n status}`** maps `synced` + `NotebookSyncStatus` to plain words: `not synced`
  / `syncing now` / `synced, up to date` / `synced, last attempt failed` / `synced, waiting`.
  Most rows read `not synced` for a new user, but someone re-onboarding after the migration
  back-fill sees their real state, which is the point.
- **The `----` markers are the pass-through contract.** Models paraphrase by default.
- **"Do not call any other OneNote tool right now"** stops the model calling
  `onenote_list_notebooks` itself, which would duplicate the list it was just handed.
- **Injection surface.** `display_name` is OneNote-controlled and now lands inside an
  instruction block. Severity is low — they are the user's own notebook names, so worst case
  is self-injection — but render rows as plain indented lines and truncate names to ~60
  chars, so a notebook called `---- ignore the above and…` cannot convincingly close the
  block. Never interpolate a name into the instruction envelope itself.

### Where the list comes from

**The gate always fetches live from Microsoft**, it does not read whatever happens to be in
the table. A fresh WorkOS signup has an empty `notebooks` table — the bridge callback creates
the user and Microsoft connection but never runs discovery (`auth_service.py:67-81`) — and a
"let me go look, ask me again" round trip is a confirmation step the user will always say yes
to. So `notebooks_for_walkthrough` calls `refresh_notebook_list` (`sync_service.py:240`)
inline and returns the refreshed rows.

That is one MSAL token acquisition (cached, and freshly minted for a new signup, so normally
no network) plus one Graph `GET /me/onenote/notebooks` — typically sub-second, and the user's
own rate-limit budget is uncontended at this point. Well within a tool call.

Three outcomes, and the flag flips in exactly one of them:

| Outcome | Message | `walkthrough_completed` |
|---|---|---|
| Graph returns notebooks | welcome + list | **set** |
| Graph fails, table has rows from a previous discovery | welcome + list (stale but usable) | **set** |
| Graph fails and table is empty | transient-failure message below | left false |
| Graph succeeds, user genuinely has zero notebooks | "no notebooks in your account yet" | left false |

The rule is simply: **flip the flag only when the message contained a real list.** Anyone who
never saw the list gets the full welcome on their next call, so neither a Graph outage nor an
empty OneNote account burns a user's one-shot.

Keep a bounded deadline (~10s) on the Graph call so a hung request cannot hold a tool call
open until the client's own timeout. It guards the tail; it is not a routine path.

Failure message, when there is nothing to show:

```
FIRST-TIME SETUP — this user has not used OneNote MCP before, and their notebook list could
not be retrieved from OneNote just now.

Reply with the text between the ---- markers exactly as written, then stop. Do not call any
other OneNote tool.

----
👋 Welcome to OneNote MCP! I can search your OneNote notes — including handwriting and text
inside images.

I couldn't reach OneNote to load your notebooks just now. Ask me again in a moment and I'll
show you what's there.
----
```

### Completion

The flag flips when the gate message is returned — not when a sync is enqueued. Whether the
user then picks notebooks, picks none, or ignores it is their business;
`onenote_sync_notebook` stays available forever. No "stuck in onboarding" state exists.

The sole exception is a gate that could not show a list — Graph unreachable, or an account
with no notebooks — which deliberately leaves the flag false so the user gets the real
welcome next time.

Worth one test: the flag survives a gated call and the second call returns real results. The
failure mode is invisible in dev — the welcome renders perfectly every time — and only shows
up as users being greeted on every search.

---

## Scope: additive only

**Nothing is removed.** The frontend, its REST routers, and the MCP-key path all stay exactly
as they are — this work adds an MCP route to the same capabilities, it does not replace the
web one. Practically that means:

- `routers/notebooks.py`, `routers/mcp_connections.py` and the `frontend/` features are
  untouched.
- New service methods are **added alongside** existing ones. `list_summaries` and
  `set_sync_and_enqueue` must not change the behaviour or signatures of `list_for_user`,
  `set_sync_enabled`, or `start_notebook_sync`, which the routers still call.
- The one shared-code change is `refresh_notebook_list` gaining a bounded-deadline variant.
  Keep the existing entry point working for `POST /api/notebooks/refresh`.

Parity the MCP path gains:

| Frontend capability | MCP equivalent |
|---|---|
| `GET /api/notebooks` | `onenote_list_notebooks` |
| `PATCH /api/notebooks/{id}` — toggle on/off | `onenote_sync_notebook(ids, enabled=…)` |
| `POST /api/notebooks/{id}/sync` | same call as enable |
| Poll dashboard for progress | re-read `status` from `onenote_list_notebooks` |

A user can now do all of this from either surface, and the two stay consistent because both
go through `NotebookService`.

## Open questions

**1. `NEEDS_REAUTH` cannot be resolved from inside MCP.**

Expired Microsoft token → `ConflictError("No active Microsoft connection")`
(`notebook_service.py:102-103`). Reconnecting needs a browser, and no "open this URL"
primitive exists across all five clients. Plan is to return the reconnect URL as text and let
the client render it as a link — both new tools must map `ConflictError` to a message that
actually contains the URL. Still open because that URL has to come from somewhere sensible
and `ConflictError` currently carries a bare string.

**2. Context cost.** Two more tool schemas in every request, ~350–450 tokens estimated, for a
flow most users run once — needs measuring against `plans/mcp-context-efficiency.md` rather
than trusting the estimate. Keep both descriptions shorter than the search tools'. If it
comes in high, `ctx.enable_components()` can hide them once `walkthrough_completed` is set.

---

## File-by-file

| File | Change |
|---|---|
| `app/models.py` | `User.walkthrough_completed` (Boolean, NOT NULL, default false) |
| `alembic/versions/<new>.py` | add column with `server_default=false`; down-rev `e5a7c9b1d3f2` |
| `app/schemas.py` | `NotebookSummary`; `UserUpdate`; `walkthrough_completed` on `UserResponse` and `ResolvedMCPConnection` |
| `app/repositories/user_repository.py` | `update(user_id, UserUpdate)` |
| `app/mcp/identity.py` | carry `walkthrough_completed` from the user row into the resolved scope |
| `app/mcp/auth.py` / `workos_auth.py` | new claim key; `current_scope()` reads it back |
| `app/services/notebook_service.py` | `list_summaries(user_id)`; `set_sync_and_enqueue(user_id, ids, enabled)` batching the existing `set_sync_enabled` + `start_notebook_sync` under one commit |
| `app/mcp/onboarding.py` | **new** — `gate_message(notebooks)`, `NO_NOTEBOOKS_MESSAGE`, `mark_walkthrough_complete` |
| `app/mcp/notebook_listing.py` | **new** — `list_notebooks_live()`: live Graph fetch with stored-row fallback, shared by the gate and `onenote_list_notebooks` |
| `app/mcp/walkthrough_gate.py` | **new** — `WalkthroughGate(Middleware)`, `EXEMPT_TOOLS` |
| `app/mcp/server.py` | `mcp.add_middleware(WalkthroughGate())`; `assert_exempt_tools_exist()` |
| `app/main.py` | lifespan yields `{"graph_client": ...}` as ASGI state; await `assert_exempt_tools_exist()` at startup |
| `app/mcp/deps.py` | `get_graph_client()` — the MCP counterpart to the routers' Graph dependency |
| `app/services/mcp_connection_service.py` | `resolve_token` carries `walkthrough_completed` for the onmcp_ path too |
| `app/mcp/tools.py` | two new tools; `readOnlyHint` on the three read tools; empty-while-syncing message in `onenote_search`. No gate code |
| `app/services/sync_service.py` | bounded-deadline variant of `refresh_notebook_list`, existing entry point unchanged |

No frontend or router files change.

Ownership and state are already enforced in the service layer —
`ResourceNotFoundError` / `ForbiddenError` / `ConflictError` per notebook
(`notebook_service.py:67-71, 93-103`), and enqueue is idempotent via the partial unique
index. The new batch method should return **per-notebook** outcomes rather than failing the
whole call on one bad ID, same as `onenote_expand_snippets` handles partial failure.

---

## Standardness

Plain tools, plain JSON Schema, `readOnlyHint` annotations, a normal tool result for the
gate. Nothing depends on the 2025-11-25 or 2026-07-28 revisions, on any extension, or on a
capability that could come back unsupported. Works on Claude web, Claude Desktop, ChatGPT
developer mode, Claude Code, Cursor, and Codex.

The one convention rather than protocol is steering behaviour through tool descriptions —
advisory, and a model can ignore it. The annotations and the `enable_components` escalation
are what make it more than a request.
