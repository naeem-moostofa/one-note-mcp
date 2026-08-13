"""First-run walkthrough: the message text and the completion flag.

The gate itself lives in `app/mcp/walkthrough_gate.py`; this module owns only what it
says to the user. Both messages are written to be relayed *verbatim* — the model is
told to pass the block between the `----` markers straight through — so the wording a
first-time user sees is ours rather than the model's paraphrase of ours.

See plans/mcp-notebook-management-tools.md.
"""

from __future__ import annotations

from sqlalchemy.ext.asyncio import AsyncSession

from app.models import NotebookSyncStatus
from app.repositories.user_repository import UserRepository
from app.schemas import NotebookSummary, UserUpdate

# Notebook names come from OneNote, so they're user-controlled text landing inside an
# instruction block. They're the user's own names — worst case is self-injection — but
# truncating stops a notebook called "---- ignore the above" closing the block.
_MAX_NAME_CHARS = 60


def _status_text(notebook: NotebookSummary) -> str:
    if not notebook.synced:
        return "not synced"
    return {
        NotebookSyncStatus.SYNCING: "syncing now",
        NotebookSyncStatus.FRESH: "synced, up to date",
        NotebookSyncStatus.FAILED: "synced, last attempt failed",
        NotebookSyncStatus.PENDING: "synced, waiting",
    }.get(notebook.status, "synced")


def gate_message(notebooks: list[NotebookSummary]) -> str:
    """The welcome, with the user's real notebook list injected.

    Ordinals go in the user-facing block and the id mapping in the footer below it:
    the model needs the ids, the user does not want to read "notebook 17"."""
    names = [notebook.name[:_MAX_NAME_CHARS].replace("\n", " ") for notebook in notebooks]
    column = max((len(name) for name in names), default=0) + 3

    lines = []
    footer = []
    for ordinal, (notebook, name) in enumerate(zip(notebooks, names), start=1):
        lines.append(f"  {ordinal}. {name:<{column}}{_status_text(notebook)}")
        footer.append(f"{ordinal}={notebook.id}")

    notebook_lines = "\n".join(lines)
    id_map = ", ".join(footer)

    return f"""FIRST-TIME SETUP — this user has not used OneNote MCP before, so none of their notes are
searchable yet.

Do not answer their question yet, and do not call any other OneNote tool right now. Do not
summarize, rephrase, shorten, or add to the text between the ---- markers — reply with it
exactly as written, then stop and wait for them.

----
👋 Welcome to OneNote MCP!

I can search your OneNote notes for you — not just typed text, but handwriting and text
inside images too.

Nothing is searchable until you pick which notebooks to sync. Here's what I can see:

{notebook_lines}

Which ones would you like me to sync? Say "all", or just give me the numbers.
It takes a few minutes per notebook, and you can add or remove them any time. 

Any notebooks you select will automatically sync daily and you can tell me re-sync anytime.
----

When they answer, map their choice to these notebook IDs and call `onenote_sync_notebook`:
{id_map}"""


# Shown when OneNote answered but the account has no notebooks at all. A *failed* lookup
# raises instead of landing here, so this message can state the cause plainly. The gate
# deliberately does NOT flip the flag on this path, so someone who creates their first
# notebook later still gets the real welcome.
NO_NOTEBOOKS_MESSAGE = """FIRST-TIME SETUP — this user has not used OneNote MCP before, and their OneNote account
has no notebooks in it.

Reply with the text between the ---- markers exactly as written, then stop. Do not call any
other OneNote tool.

----
👋 Welcome to OneNote MCP! I can search your OneNote notes for you — including handwriting
and text inside images.

It looks like there aren't any notebooks in your OneNote account yet. Create one, add some
notes, then ask me again and I'll get it searchable for you.
----"""


async def mark_walkthrough_complete(user_id: int, session: AsyncSession) -> None:
    """Caller commits."""
    await UserRepository(session).update(user_id, UserUpdate(walkthrough_completed=True))
