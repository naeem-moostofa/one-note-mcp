"""Integration test with an isolated loopback Postgres cluster and synthetic notes.

From backend: uv run python -m scripts.smoke_drain (put PostgreSQL bin on PATH).
No AWS, Graph, Vision or existing Postgres connection is used.
"""

import asyncio
import json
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
    from app.clients.graph_client import GraphClient
    from app.core.config import settings
    from app.core.database import AsyncSessionLocal, engine
    from app.core.exceptions import GraphDeferred
    from app.models import (
        MicrosoftConnection,
        Notebook,
        NotebookSyncStatus,
        Page,
        SyncJob,
        SyncJobStatus,
        User,
    )
    from app.schemas import (
        GraphList,
        GraphPage,
        GraphPageContent,
        GraphPageElement,
        GraphSection,
        PageContentSyncResult,
    )
    from app.services.notebook_service import NotebookService
    from app.services.sync_dispatch import DispatchError
    from app.services.sync_service import SyncService
    from app.utils.pdf_extract import PdfText
    from sqlalchemy import func, select, text, update
    from sync import drain

    async with AsyncSessionLocal.begin() as db:
        assert await db.scalar(text("SHOW lock_timeout")) == "10s"
        db.add(User(id=41, microsoft_oid="one", email="one@test.invalid", display_name="one"))
        await db.flush()
        db.add(MicrosoftConnection(id=1, user_id=41, encrypted_msal_token_cache="fake"))
        db.add(Notebook(id=1, user_id=41, onenote_id="one", display_name="Notebook", sync_enabled=True))
    async with AsyncSessionLocal() as db:
        service = NotebookService(db)
        try:
            await service.start_notebook_sync(41, 1)
        except DispatchError:
            pass
        else:
            raise AssertionError("API-only stage accepted a sync")
        settings.SYNC_WORKER_ALIAS = "mock"
        with patch("app.services.sync_dispatch._dispatch", side_effect=RuntimeError):
            try:
                await service.start_notebook_sync(41, 1)
            except DispatchError:
                pass
            else:
                raise AssertionError("Lost wake-up not reported")
        with patch("app.services.sync_dispatch._dispatch") as dispatch:
            assert not await service.start_notebook_sync(41, 1)
            dispatch.assert_called_once()

    settings.LAMBDA_COMPONENT = "worker"
    # Deduplication plus concurrent claims. Crash after claim and expire the lease.
    winners = [j for j in await asyncio.gather(drain.claim(), drain.claim()) if j]
    assert len(winners) == 1
    old = winners[0]
    assert old.user_id == 41 and old.microsoft_connection_id == 1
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
    with_pdf = GraphPageContent(
        elements=[GraphPageElement(kind="pdf_attachment", resource_url="https://example.test/notes.pdf")],
        ink_strokes=[],
        has_handwriting=False,
    )
    # Interrupt the second OneNote page halfway through its PDF. Only this
    # unfinished page repeats OCR. The first page has already committed.
    vision = AsyncMock(
        side_effect=["first page", "second page", "slide one", "second page", "slide one", "slide two"]
    )
    context = Mock()
    context.get_remaining_time_in_millis.return_value = 800000
    with (
        patch.object(SyncService, "_acquire_token", return_value="fake"),
        patch.object(GraphClient, "get_sections", return_value=sections),
        patch.object(GraphClient, "get_pages", return_value=pages) as listing,
        patch.object(
            GraphClient, "get_page_content_with_ink", side_effect=[content, with_pdf, with_pdf]
        ) as fetch,
        patch.object(GraphClient, "get_page_image", return_value=b"pdf"),
        patch("app.services.sync_service.composite_page", return_value=b"ink"),
        patch("app.utils.pdf_extract.extract_pdf_text", return_value=PdfText(["", ""], [0, 1])),
        patch(
            "app.utils.pdf_extract.render_pdf_page",
            side_effect=[b"one", GraphDeferred(modified + timedelta(seconds=90)), b"one", b"two"],
        ),
        patch.object(drain, "get_ocr_client", return_value=Mock(run_ocr_async=vision)),
        patch.object(drain, "schedule") as schedule,
    ):
        short = Mock()
        short.get_remaining_time_in_millis.return_value = 20_000
        assert (await drain.drain({"action": "drain"}, short))["processed"] == 0
        assert schedule.called and not fetch.called
        with patch("builtins.print") as output:
            assert (await drain.drain({"action": "drain"}, context))["processed"] == 1
        events = [json.loads(c.args[0]) for c in output.call_args_list]
        timings = [e for e in events if e["event"] == "sync_page"]
        assert [e["committed"] for e in timings] == [True, False]
        assert all(set(e) == {"event", "committed", "duration_ms"} and e["duration_ms"] >= 0 for e in timings)
        async with AsyncSessionLocal() as db:
            row = await db.get(SyncJob, job.id)
            assert row.status == SyncJobStatus.PENDING and row.attempts == 1, row.last_error
            assert (
                await db.scalar(select(func.count(Page.id)).where(Page.source_modified_at.is_not(None))) == 1
            )
            first, second = (await db.scalars(select(Page).order_by(Page.onenote_id))).all()
            assert first.content == "safe\n\nfirst page" and second.content is None
            assert vision.await_count == 3

        # A stale worker cannot commit the unfinished page.
        async with drain.JobSession(engine, info={"job": old}) as db:
            checkpoint = drain.Checkpoint(db, old, row)
            service = SyncService(db, Mock(), Mock(), checkpoint=checkpoint)
            try:
                await service._apply_page_content_result(
                    PageContentSyncResult(page_id=second.id, onenote_id="p2", content="stale"), modified
                )
            except drain.LostLease:
                await db.rollback()
            else:
                raise AssertionError("Stale worker committed page content")
        async with AsyncSessionLocal() as db:
            assert (await db.get(Page, second.id)).content is None
        await due()
        await drain.drain({"action": "drain"}, context)
        assert all(c.kwargs["microsoft_connection_id"] == 1 for c in fetch.await_args_list)
        assert schedule.called and [c.args[1] for c in fetch.await_args_list] == ["p1", "p2", "p2"]
        async with AsyncSessionLocal() as db:
            row = await db.get(SyncJob, job.id)
            assert row.status == SyncJobStatus.SUCCEEDED, row.last_error
            assert (await db.get(Notebook, 1)).sync_status == NotebookSyncStatus.FRESH
            assert await db.scalar(select(func.count(Page.id))) == 2
            assert (await db.get(Page, second.id)).content == "slide one\n\nslide two\n\nsecond page"
            assert [c.args[0] for c in vision.await_args_list] == [
                b"ink", b"ink", b"one", b"ink", b"one", b"two"
            ]
        # Unchanged notebook must not call OCR again.
        async with AsyncSessionLocal() as db:
            await NotebookService(db).start_notebook_sync(41, 1)
        await drain.drain({"action": "drain"}, context)
        assert fetch.await_count == 3 and await drain.next_wake() is None
        # The original pre-migration rows have no per-page version.
        async with AsyncSessionLocal.begin() as db:
            await db.execute(update(Page).values(source_modified_at=None))
        async with AsyncSessionLocal() as db:
            await NotebookService(db).start_notebook_sync(41, 1)
        await drain.drain({"action": "drain"}, context)
        assert fetch.await_count == 3 and await drain.next_wake() is None
        # A partial scan cannot erase content.
        listing.return_value = GraphList(items=[], complete=False)
        async with AsyncSessionLocal() as db:
            await NotebookService(db).start_notebook_sync(41, 1)
        await drain.drain({"action": "drain"}, context)
        async with AsyncSessionLocal() as db:
            assert await db.scalar(select(func.count(Page.id))) == 2
            assert await drain.next_wake() is not None

        # The incomplete scan scheduled a retry. Exhaust it without raising out of Lambda.
        async with AsyncSessionLocal.begin() as db:
            await db.execute(
                update(SyncJob)
                .where(SyncJob.status == SyncJobStatus.PENDING)
                .values(max_attempts=SyncJob.attempts + 1)
            )
        await due()
        with patch("builtins.print") as output:
            assert (await drain.drain({"action": "drain"}, context))["processed"] == 1
        event = json.loads(output.call_args.args[0])
        assert event["event"] == "sync_job" and event["result"] == "failed"
        assert set(event) == {"event", "result", "attempt"}

        # Lease exhaustion also needs a signal when the reaper finds no next job.
        async with AsyncSessionLocal() as db:
            await NotebookService(db).start_notebook_sync(41, 1)
        orphan = await drain.claim()
        async with AsyncSessionLocal.begin() as db:
            await db.execute(
                update(SyncJob)
                .where(SyncJob.id == orphan.id)
                .values(
                    max_attempts=orphan.attempts,
                    lease_expires_at=func.now() - timedelta(seconds=1),
                )
            )
        with patch("builtins.print") as output:
            assert await drain.claim() is None
            assert await drain.claim() is None
        output.assert_called_once()
        assert json.loads(output.call_args.args[0]) == {
            "event": "sync_job",
            "result": "failed",
            "reason": "lease_expired",
        }

    await check_retention()
    await check_graph_limits()


async def check_retention():
    from app.core.database import AsyncSessionLocal
    from app.models import Page, SyncJob, SyncJobKind, SyncJobSource, SyncJobStatus
    from sqlalchemy import select
    from sync import drain

    now = datetime.now(UTC)
    # Old creation times must not cause recently finished jobs to expire.
    cases = [
        (SyncJobStatus.SUCCEEDED, 8), (SyncJobStatus.SUCCEEDED, 6),
        (SyncJobStatus.FAILED, 31), (SyncJobStatus.FAILED, 29),
        (SyncJobStatus.CANCELLED, 31), (SyncJobStatus.CANCELLED, 29),
        (SyncJobStatus.PENDING, None), (SyncJobStatus.RUNNING, None),
    ]
    async with AsyncSessionLocal.begin() as db:
        for i, (status, age) in enumerate(cases, 1):
            discovery = status == SyncJobStatus.PENDING
            db.add(SyncJob(
                id=-i, user_id=41, microsoft_connection_id=1, source=SyncJobSource.AUTO,
                kind=SyncJobKind.DISCOVERY if discovery else SyncJobKind.NOTEBOOK_CONTENT,
                notebook_id=None if discovery else 1, status=status, created_at=now - timedelta(days=60),
                finished_at=now - timedelta(days=age) if age else None,
            ))

    async def remaining():
        async with AsyncSessionLocal() as db:
            return set(await db.scalars(select(SyncJob.id).where(SyncJob.id < 0)))

    # Leave no time for claims, so the test observes the discovery and cleanup step alone.
    context = Mock()
    context.get_remaining_time_in_millis.return_value = 20_000
    with patch.object(drain, "schedule"), patch.dict(os.environ, DISCOVERY_ENABLED="false"):
        assert await drain.drain({"action": "discover"}, context) == {"status": "paused"}
        await drain.drain({"action": "drain"}, context)
        assert len(await remaining()) == len(cases)
        os.environ["DISCOVERY_ENABLED"] = "true"
        for _ in range(2):
            await drain.drain({"action": "discover"}, context)
            assert await remaining() == {-2, -4, -6, -7, -8}
    async with AsyncSessionLocal() as db:
        assert await db.scalar(select(Page.content).where(Page.onenote_id == "p1")) == "safe\n\nfirst page"


async def check_graph_limits():
    import httpx
    from app.clients.graph_client import GraphClient
    from app.core.config import Settings, settings
    from app.core.database import AsyncSessionLocal
    from app.core.exceptions import GraphDeferred
    from app.models import GraphBudget, MicrosoftConnection, User
    from app.repositories.graph_budget_repository import GraphBudgetRepository
    from app.schemas import GraphBudgetState, GraphBudgetUpdate
    from app.services.graph_rate_limiter import (
        SharedGraphRateLimiter,
        _reserve,
        create_graph_client,
    )
    from sqlalchemy import func, select, text

    async def deferred(attempt):
        try:
            await attempt
        except GraphDeferred as error:
            return error.retry_at
        raise AssertionError("Expected Graph deferral")

    now = datetime.now(UTC)
    minute, hour = timedelta(minutes=1), timedelta(hours=1)
    # Pin the shipped defaults even when the developer has local overrides.
    per_minute = Settings.model_fields["SYNC_GRAPH_RATE_PER_MINUTE"].default
    per_hour = Settings.model_fields["SYNC_GRAPH_RATE_PER_HOUR"].default
    assert (per_minute, per_hour) == (100, 400)
    with patch.multiple(settings, SYNC_GRAPH_RATE_PER_MINUTE=per_minute, SYNC_GRAPH_RATE_PER_HOUR=per_hour):
        state = GraphBudgetState()
        for i in range(4):
            batch = now + i * minute
            for _ in range(100):
                assert _reserve(state, batch) is None
            deadline = batch + minute if i < 3 else now + hour
            assert _reserve(state, batch) == deadline
            assert _reserve(state, deadline - timedelta(microseconds=1)) == deadline
        assert _reserve(state, now + hour) is None
        assert len(state.starts) == 301

    with patch.multiple(settings, SYNC_GRAPH_RATE_PER_MINUTE=1, SYNC_GRAPH_RATE_PER_HOUR=2):
        # The hour wins when both windows are full. Exact boundaries are reusable.
        state = GraphBudgetState(starts=[now - 2 * minute, now])
        assert _reserve(state, now) == now - 2 * minute + hour
        assert _reserve(state, now - 2 * minute + hour) is None
        assert len(state.starts) == 2
        assert _reserve(state, now - minute + hour) == now + hour
        assert _reserve(state, now + hour) is None
        assert _reserve(GraphBudgetState(starts=[now]), now + minute) is None
        blocked = GraphBudgetState(starts=[now - hour, now])
        assert _reserve(blocked, now) == now + minute
        assert blocked.starts == [now - hour, now]

        # Neither kind of read should implicitly create a row.
        async with AsyncSessionLocal.begin() as db:
            budgets = GraphBudgetRepository(db)
            assert await budgets.get_by_microsoft_connection_id(1) is None
            assert await budgets.get_by_microsoft_connection_id(1, for_update=True) is None
            assert await db.get(GraphBudget, 1) is None

        # Race independent sessions against a missing row. Only one may reserve.
        results = await asyncio.gather(
            *(SharedGraphRateLimiter().acquire(1) for _ in range(8)), return_exceptions=True
        )
        assert results.count(None) == 1, results
        assert sum(isinstance(r, GraphDeferred) for r in results) == 7, results
        async with AsyncSessionLocal() as db:
            starts = (await db.get(GraphBudget, 1)).starts
            assert len(starts) == 1
            assert all(r.retry_at == starts[0] + minute for r in results if r is not None)

    # A queued reservation needs the time when it wins the lock, even if it waited
    # long enough for a rate window to expire. Observe the wait on this test DB.
    async with AsyncSessionLocal.begin() as waiter:
        pid = await waiter.scalar(select(func.pg_backend_pid()))
        async with AsyncSessionLocal.begin() as holder:
            await GraphBudgetRepository(holder).get_by_microsoft_connection_id(1, for_update=True)
            pending = asyncio.create_task(
                GraphBudgetRepository(waiter).get_by_microsoft_connection_id(1, for_update=True)
            )
            async with asyncio.timeout(5):
                while not await holder.scalar(
                    text("SELECT pg_backend_pid() = ANY(pg_blocking_pids(:pid))"), {"pid": pid}
                ):
                    await asyncio.sleep(0.01)
            before_release = await holder.scalar(select(func.clock_timestamp()))
        assert (await pending).checked_at >= before_release

    async with AsyncSessionLocal.begin() as db:
        db.add(User(id=2, microsoft_oid="two", email="two@test.invalid", display_name="two"))
        await db.flush()
        db.add(MicrosoftConnection(id=2, user_id=2, encrypted_msal_token_cache="fake"))

    # Throttling on beta must not trigger the HTML fallback or an immediate retry.
    respond = Mock(return_value=httpx.Response(429, headers={"Retry-After": "300"}))
    async with GraphClient(limiter=SharedGraphRateLimiter(), transport=httpx.MockTransport(respond)) as graph:
        until = await deferred(graph.get_page_content_with_ink("test", "page", microsoft_connection_id=1))
        assert until >= now + timedelta(seconds=300)
        respond.assert_called_once()

    # A shorter cooldown cannot undo the first one. New API/worker
    # clients must see the deadline before issuing any HTTP request.
    assert await deferred(SharedGraphRateLimiter().throttle(1, 5)) == until
    for component in ("api", "worker"):
        with patch.object(settings, "LAMBDA_COMPONENT", component):
            async with create_graph_client() as graph:
                with patch.object(graph._client, "get", side_effect=AssertionError("HTTP during cooldown")) as get:
                    assert await deferred(graph.get_notebooks("test", microsoft_connection_id=1)) == until
                    get.assert_not_called()

    # A throttle can be the first write. The longest deadline must survive racing writers.
    async with AsyncSessionLocal() as db:
        before = await db.scalar(select(func.clock_timestamp()))
    deadlines = await asyncio.gather(
        *(deferred(SharedGraphRateLimiter().throttle(2, seconds)) for seconds in (5, 0, 10, 15))
    )
    assert await deferred(SharedGraphRateLimiter().acquire(2)) == max(deadlines)
    async with AsyncSessionLocal.begin() as db:
        budgets = GraphBudgetRepository(db)
        await budgets.create(2)  # A duplicate insert must preserve the cooldown.
        state = await budgets.get_by_microsoft_connection_id(2, for_update=True)
        # A missing Retry-After defaults to 60 seconds, measured on the database clock.
        assert before + minute <= deadlines[1] <= state.checked_at + minute
        assert state.starts == [] and state.retry_at == max(deadlines)
        await budgets.update(2, GraphBudgetUpdate(retry_at=before))
    await SharedGraphRateLimiter().acquire(2)
    async with AsyncSessionLocal() as db:
        assert len((await db.get(GraphBudget, 1)).starts) == 2
        state = await GraphBudgetRepository(db).get_by_microsoft_connection_id(2)
        assert len(state.starts) == 1 and state.retry_at == before

    # Race for the last slot at the actual default. Only the winner may send HTTP.
    async with AsyncSessionLocal.begin() as db:
        row = await db.get(GraphBudget, 2)
        row.starts = [await db.scalar(select(func.clock_timestamp()))] * 99
    images = Mock(return_value=httpx.Response(200, content=b"image"))
    with patch.multiple(settings, SYNC_GRAPH_RATE_PER_MINUTE=per_minute, SYNC_GRAPH_RATE_PER_HOUR=per_hour):
        async with GraphClient(limiter=SharedGraphRateLimiter(), transport=httpx.MockTransport(images)) as graph:
            attempts = await asyncio.gather(
                *(graph.get_page_image("test", f"https://example.test/{i}/$value", microsoft_connection_id=2)
                  for i in range(5)),
                return_exceptions=True,
            )
    images.assert_called_once()
    assert attempts.count(b"image") == 1
    assert sum(isinstance(result, GraphDeferred) for result in attempts) == 4
    async with AsyncSessionLocal() as db:
        assert len((await db.get(GraphBudget, 2)).starts) == 100

    # A rejected reservation must not fall back to another endpoint or send unmetered HTTP.
    respond.reset_mock()
    limiter = SharedGraphRateLimiter()
    failed = AsyncMock(side_effect=RuntimeError("database unavailable"))
    with patch.object(limiter, "acquire", failed):
        async with GraphClient(limiter=limiter, transport=httpx.MockTransport(respond)) as graph:
            try:
                await graph.get_page_content_with_ink("test", "page", microsoft_connection_id=2)
            except RuntimeError:
                pass
            else:
                raise AssertionError("Expected reservation failure")
            failed.assert_awaited_once()
            respond.assert_not_called()

    # A fresh local client must remember the previous client's minute limit.
    with (
        patch.multiple(settings, LAMBDA_COMPONENT="", SYNC_GRAPH_RATE_PER_MINUTE=1),
        patch("app.services.graph_rate_limiter.datetime") as clock,
        patch("app.services.graph_rate_limiter.asyncio.sleep", new_callable=AsyncMock) as sleep,
    ):
        clock.now.side_effect = [now, now, now + minute]
        for _ in range(2):
            async with create_graph_client() as graph:
                with patch.object(graph._client, "get", return_value=Mock(status_code=200)):
                    await graph.get_page_content("test", "page", microsoft_connection_id=3)
        sleep.assert_awaited_once_with(60)


async def check_lambda_migration():
    """Exercise the single migration in both directions on existing notes and jobs."""
    import asyncpg

    db = await asyncpg.connect(
        host="127.0.0.1",
        port=int(os.environ["POSTGRES_PORT"]),
        user="localtest",
        database="postgres",
        password=os.environ["POSTGRES_PASSWORD"],
    )
    try:
        await db.execute("""
            INSERT INTO users (id, microsoft_oid, email, display_name)
                VALUES (41, 'test', 'test@example.invalid', 'Test');
            INSERT INTO microsoft_connections (id, user_id, encrypted_msal_token_cache, status)
                VALUES (52, 41, 'fake', 'ACTIVE');
            INSERT INTO mcp_connections (id, user_id, token_hash, scope_all_notebooks)
                VALUES (63, 41, 'fake', true);
            INSERT INTO notebooks (id, user_id, onenote_id, display_name, sync_enabled)
                VALUES (71, 41, 'nb', 'Notes', true);
            INSERT INTO sections (id, notebook_id, onenote_id, display_name)
                VALUES (81, 71, 'section', 'Lectures');
            INSERT INTO pages (id, section_id, onenote_id, content, sync_status)
                VALUES (91, 81, 'page', 'Existing OCR text', 'FRESH');
            INSERT INTO sync_jobs (kind, connection_id, user_id, source, attempts)
                VALUES ('DISCOVERY', 52, 41, 'AUTO', 3);
        """)
        for direction, revision, column in (
            ("upgrade", "head", "microsoft_connection_id"),
            ("downgrade", "f7b3d1e9a204", "connection_id"),
            ("upgrade", "head", "microsoft_connection_id"),
        ):
            await asyncio.to_thread(
                subprocess.run, [sys.executable, "-m", "alembic", direction, revision], check=True
            )
            row = await db.fetchrow(f"SELECT {column}, attempts FROM sync_jobs WHERE user_id = 41")
            assert tuple(row) == (52, 3)
            assert await db.fetchval("SELECT content FROM pages WHERE id = 91") == "Existing OCR text"
            assert await db.fetchval("SELECT to_regclass('sync_ocr_checkpoints')") is None
            if direction == "upgrade":
                assert await db.fetchval("SELECT generation FROM sync_jobs") == 0
                assert await db.fetchval("SELECT source_modified_at FROM pages WHERE id = 91") is None
                await db.execute("INSERT INTO graph_budgets (microsoft_connection_id) VALUES (52)")
            else:
                assert await db.fetchval("SELECT to_regclass('graph_budgets')") is None
            # The partial unique index must still reject a duplicate discovery job.
            duplicate = await db.fetchval(f"""
                INSERT INTO sync_jobs (kind, {column}, user_id, source) VALUES ('DISCOVERY', 52, 41, 'AUTO')
                ON CONFLICT DO NOTHING RETURNING id
            """)
            assert duplicate is None
        await db.execute("DELETE FROM microsoft_connections WHERE id = 52")
        assert not await db.fetchval("SELECT EXISTS (SELECT FROM sync_jobs)")
        assert not await db.fetchval("SELECT EXISTS (SELECT FROM graph_budgets)")
        assert await db.fetchval("SELECT user_id FROM mcp_connections WHERE id = 63") == 41
        await db.execute("DELETE FROM users WHERE id = 41")
    finally:
        await db.close()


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
            subprocess.run([sys.executable, "-m", "alembic", "upgrade", "f7b3d1e9a204"], check=True)
            asyncio.run(check_lambda_migration())
            os.environ["POSTGRES_POOLED"] = "true"
            asyncio.run(check())
        finally:
            subprocess.run([*ctl, "stop", "-m", "fast"], check=True)
    print("PostgreSQL sync recovery checks passed")


if __name__ == "__main__":
    main()
