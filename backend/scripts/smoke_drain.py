"""Integration test with an isolated loopback Postgres cluster and synthetic notes.

From backend: uv run python -m scripts.smoke_drain (put PostgreSQL bin on PATH).
No AWS, Graph, Vision or existing Postgres connection is used.
"""

import asyncio
import os
import secrets
import socket
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import AsyncMock, Mock, patch


async def check():
    from sqlalchemy import func, select, text, update

    from app.clients.graph_budget import GraphDeferred, reserve
    from app.clients.graph_client import GraphClient
    from app.core.config import settings
    from app.core.database import AsyncSessionLocal
    from app.models import (
        MicrosoftConnection,
        Notebook,
        NotebookSyncStatus,
        Page,
        SyncJob,
        SyncJobStatus,
        SyncOCRCache,
        User,
    )
    from app.schemas import (
        GraphList,
        GraphPage,
        GraphPageContent,
        GraphPageElement,
        GraphSection,
    )
    from app.services.notebook_service import NotebookService
    from app.services.sync_dispatch import DispatchError
    from app.services.sync_service import SyncService
    from sync import drain

    async with AsyncSessionLocal.begin() as db:
        assert await db.scalar(text("SHOW lock_timeout")) == "10s"
        db.add(User(id=1, microsoft_oid="one", email="one@test.invalid", display_name="one"))
        await db.flush()
        db.add(MicrosoftConnection(id=1, user_id=1, encrypted_msal_token_cache="fake"))
        db.add(Notebook(id=1, user_id=1, onenote_id="one", display_name="Notebook", sync_enabled=True))
    async with AsyncSessionLocal() as db:
        service = NotebookService(db)
        try:
            await service.start_notebook_sync(1, 1)
        except DispatchError:
            pass
        else:
            raise AssertionError("API-only stage accepted a sync")
        settings.SYNC_WORKER_ALIAS = "mock"
        with patch("app.services.sync_dispatch._dispatch", side_effect=RuntimeError):
            try:
                await service.start_notebook_sync(1, 1)
            except DispatchError:
                pass
            else:
                raise AssertionError("Lost wake-up not reported")
        with patch("app.services.sync_dispatch._dispatch") as dispatch:
            assert not await service.start_notebook_sync(1, 1)
            dispatch.assert_called_once()

    settings.LAMBDA_COMPONENT = "worker"
    # Deduplication plus concurrent claims. Crash after claim and expire the lease.
    winners = [j for j in await asyncio.gather(drain.claim(), drain.claim()) if j]
    assert len(winners) == 1
    old = winners[0]
    async with AsyncSessionLocal.begin() as db:
        await db.execute(update(SyncJob).values(lease_expires_at=func.now() - timedelta(seconds=1)))
    job = await drain.claim()
    assert job.generation > old.generation
    try:
        await drain.finish(old, "succeeded")
    except drain.LostLease:
        pass
    else:
        raise AssertionError("Stale owner succeeded")
    with patch.object(drain, "get_ocr_client") as ocr:
        ocr.return_value.run_ocr_async = AsyncMock(return_value="cached")
        async with AsyncSessionLocal() as db:
            row = await db.get(SyncJob, job.id)
            for _ in range(2):
                assert await drain.Checkpoint(db, job, row).run_ocr_async(b"png") == "cached"
        assert ocr.return_value.run_ocr_async.await_count == 1
    await drain.finish(job, "yield")

    async def due():
        async with AsyncSessionLocal.begin() as db:
            await db.execute(update(SyncJob).values(next_run_at=func.now()))

    await due()
    modified = datetime.now(UTC)
    sections = GraphList(items=[GraphSection(id="s1", display_name="notes")], complete=True)
    pages = GraphList(
        items=[GraphPage(id=k, last_modified_datetime=modified) for k in ("p1", "p2")], complete=True
    )
    content = GraphPageContent(
        elements=[GraphPageElement(kind="text", text="safe")], ink_strokes=[], has_handwriting=False
    )
    context = Mock()
    context.get_remaining_time_in_millis.return_value = 800000
    with (
        patch.object(SyncService, "_acquire_token", return_value="fake"),
        patch.object(GraphClient, "get_sections", return_value=sections),
        patch.object(GraphClient, "get_pages", return_value=pages) as listing,
        patch.object(
            GraphClient,
            "get_page_content_with_ink",
            side_effect=[content, GraphDeferred(modified + timedelta(seconds=90)), content],
        ) as fetch,
        patch.object(drain, "schedule") as schedule,
    ):
        short = Mock()
        short.get_remaining_time_in_millis.return_value = 20_000
        assert (await drain.drain({"action": "drain"}, short))["processed"] == 0
        assert schedule.called and not fetch.called
        assert (await drain.drain({"action": "drain"}, context))["processed"] == 1
        async with AsyncSessionLocal() as db:
            row = await db.get(SyncJob, job.id)
            assert row.status == SyncJobStatus.PENDING and row.attempts == 1, row.last_error
            assert (
                await db.scalar(select(func.count(Page.id)).where(Page.source_modified_at.is_not(None))) == 1
            )
        await due()
        await drain.drain({"action": "drain"}, context)
        assert schedule.called and [c.args[1] for c in fetch.await_args_list] == ["p1", "p2", "p2"]
        async with AsyncSessionLocal() as db:
            row = await db.get(SyncJob, job.id)
            assert row.status == SyncJobStatus.SUCCEEDED, row.last_error
            assert (await db.get(Notebook, 1)).sync_status == NotebookSyncStatus.FRESH
            assert await db.scalar(select(func.count(Page.id))) == 2
            assert await db.scalar(select(func.count(SyncOCRCache.job_id))) == 0
        # Unchanged notebook must not call OCR again.
        async with AsyncSessionLocal() as db:
            await NotebookService(db).start_notebook_sync(1, 1)
        await drain.drain({"action": "drain"}, context)
        assert fetch.await_count == 3 and await drain.next_wake() is None
        # The original pre-migration rows have no per-page version.
        async with AsyncSessionLocal.begin() as db:
            await db.execute(update(Page).values(source_modified_at=None))
        async with AsyncSessionLocal() as db:
            await NotebookService(db).start_notebook_sync(1, 1)
        await drain.drain({"action": "drain"}, context)
        assert fetch.await_count == 3 and await drain.next_wake() is None
        # A partial scan cannot erase content.
        listing.return_value = GraphList(items=[], complete=False)
        async with AsyncSessionLocal() as db:
            await NotebookService(db).start_notebook_sync(1, 1)
        await drain.drain({"action": "drain"}, context)
        async with AsyncSessionLocal() as db:
            assert await db.scalar(select(func.count(Page.id))) == 2
            assert await drain.next_wake() is not None

    # API and worker share this same connection's rolling budget.
    settings.SYNC_GRAPH_RATE_PER_MINUTE = 1
    await reserve(1)
    try:
        await reserve(1)
    except GraphDeferred:
        pass
    else:
        raise AssertionError("Minute limit bypassed")
    settings.SYNC_GRAPH_RATE_PER_MINUTE = 90
    for cooldown in (60, None):
        try:
            await reserve(1, cooldown=cooldown)
        except GraphDeferred as error:
            assert error.retry_at > datetime.now(UTC)
        else:
            raise AssertionError("Retry deadline not persisted")


def main():
    with TemporaryDirectory() as tmp:
        root = Path(tmp)
        data = root / "data"
        password = secrets.token_hex(20) + "%@:/"
        pw = root / "pw"
        pw.write_text(password)
        subprocess.run(
            [
                "initdb",
                "-D",
                data,
                "-U",
                "localtest",
                "--pwfile",
                pw,
                "--auth=scram-sha-256",
                "--no-locale",
                "-E",
                "UTF8",
            ],
            check=True,
            stdout=subprocess.DEVNULL,
        )
        pw.unlink()
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = str(sock.getsockname()[1])
        os.environ.update(
            POSTGRES_HOST="127.0.0.1",
            POSTGRES_PORT=port,
            POSTGRES_USER="localtest",
            POSTGRES_PASSWORD=password,
            POSTGRES_DB="postgres",
            POSTGRES_TLS="false",
            POSTGRES_POOLED="false",
            LAMBDA_COMPONENT="api",
            SYNC_WORKER_ALIAS="",
            SYNC_ENABLED="true",
            AWS_EC2_METADATA_DISABLED="true",
        )
        from dotenv import dotenv_values

        for key, value in dotenv_values(".env.example").items():
            os.environ.setdefault(key, value or "test")
        ctl = ["pg_ctl", "-D", data, "-w"]
        subprocess.run([*ctl, "-l", root / "log", "-o", f"-h 127.0.0.1 -p {port}", "start"], check=True)
        try:
            for command in (["upgrade", "head"], ["downgrade", "f7b3d1e9a204"], ["upgrade", "head"]):
                subprocess.run([sys.executable, "-m", "alembic", *command], check=True)
            os.environ["POSTGRES_POOLED"] = "true"
            asyncio.run(check())
        finally:
            subprocess.run([*ctl, "stop", "-m", "fast"], check=True)
    print("PostgreSQL sync recovery checks passed")


if __name__ == "__main__":
    main()
