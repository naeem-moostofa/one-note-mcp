"""One bounded Lambda invocation. Postgres owns work, leases and progress."""

import asyncio
import hashlib
import json
import os
from datetime import UTC, datetime, timedelta

from sqlalchemy import func, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.clients.msal_client import get_msal_client
from app.clients.ocr_client import get_ocr_client
from app.core.database import AsyncSessionLocal, engine
from app.core.exceptions import GraphDeferred
from app.models import (
    MicrosoftConnection,
    Notebook,
    NotebookSyncStatus,
    SyncJob,
    SyncJobKind,
    SyncJobSource,
    SyncJobStatus,
)
from app.repositories.notebook_repository import NotebookRepository
from app.repositories.sync_job_repository import SyncJobRepository
from app.repositories.sync_ocr_checkpoint_repository import SyncOCRCheckpointRepository
from app.schemas import NotebookUpdate, SyncJobResponse
from app.services.graph_rate_limiter import create_graph_client
from app.services.sync_service import SyncService, _build_fresh_notebook_update
from sync.run import enqueue_jobs
from sync.worker import retry_delay_seconds

# Longer than the Lambda hard timeout, including a margin for platform freezes.
LEASE_SECONDS = 960
RESERVE_MS = 45_000


class LostLease(Exception):
    pass


async def fence(session, job):
    owner = await session.scalar(
        select(SyncJob.id)
        .where(
            SyncJob.id == job.id,
            SyncJob.generation == job.generation,
            SyncJob.status == SyncJobStatus.RUNNING,
            SyncJob.lease_expires_at > func.clock_timestamp(),
        )
        .with_for_update()
    )
    if owner is None:
        raise LostLease


class JobSession(AsyncSession):
    """Fence all SyncService commits, including page writes and token refreshes."""

    async def commit(self):
        await fence(self, self.info["job"])
        await super().commit()


class Checkpoint:
    def __init__(self, session, job, row, deadline=None):
        self.session = session
        self.job = job
        self.deadline = deadline
        self.done = set(row.completed_sections)
        self.latest = row.latest_modified

    async def finish_section(self, section_id, modified):
        self.done.add(section_id)
        if modified and (not self.latest or modified > self.latest):
            self.latest = modified
        await self.session.execute(
            update(SyncJob)
            .where(SyncJob.id == self.job.id)
            .values(
                completed_sections=sorted(self.done),
                latest_modified=self.latest,
            )
        )
        await self.session.commit()

    async def clear_page_ocr(self, page_id: int) -> None:
        # Use the page writer's transaction. A failed page commit must keep its checkpoints.
        await SyncOCRCheckpointRepository(self.session).delete_by_job_and_page(self.job.id, page_id)

    async def run_ocr_async(self, page_id: int, image_bytes: bytes) -> str:
        digest = hashlib.sha256(image_bytes).hexdigest()
        async with AsyncSessionLocal() as session:
            saved = await SyncOCRCheckpointRepository(session).get_result(self.job.id, page_id, digest)
            if saved is not None:
                return saved
        # Avoid starting a blocking Vision call too near the cutoff to persist it.
        if self.deadline is not None and self.deadline - asyncio.get_running_loop().time() < 70:
            raise GraphDeferred(datetime.now(UTC))
        result = await get_ocr_client().run_ocr_async(image_bytes)
        # Persist each result independently so an interrupted page can reuse it on retry.
        async with AsyncSessionLocal.begin() as session:
            await fence(session, self.job)
            await SyncOCRCheckpointRepository(session).create(self.job.id, page_id, digest, result)
        return result


async def claim() -> SyncJobResponse | None:
    async with AsyncSessionLocal.begin() as session:
        # The lock is transaction-local, so this works through a Neon pooler.
        # Once committed, the RUNNING row is the exclusive lease for the queue.
        await session.execute(text("SELECT pg_advisory_xact_lock(17640328)"))
        jobs = SyncJobRepository(session)
        expired = await jobs.reap_expired()
        if expired.failed_notebook_ids:
            await NotebookRepository(session).update_many(
                expired.failed_notebook_ids, NotebookUpdate(sync_status=NotebookSyncStatus.FAILED)
            )
        await SyncOCRCheckpointRepository(session).delete_by_job_statuses(
            [SyncJobStatus.CANCELLED, SyncJobStatus.FAILED]
        )
        running = await session.scalar(select(SyncJob.id).where(SyncJob.status == SyncJobStatus.RUNNING))
        job = None if running else await jobs.claim_next(lease_seconds=LEASE_SECONDS)
    # Report terminal failures only after commit, even when there is no more work.
    for _ in range(expired.failed_count):
        print(json.dumps({"event": "sync_job", "result": "failed", "reason": "lease_expired"}), flush=True)
    return job


async def execute(job, deadline):
    async with (
        JobSession(engine, expire_on_commit=False, info={"job": job}) as session,
        create_graph_client() as graph,
    ):
        row = await session.get(SyncJob, job.id)
        if row is None:
            raise LostLease
        checkpoint = Checkpoint(session, job, row, deadline)
        service = SyncService(
            session,
            graph,
            get_msal_client(),
            page_worker_concurrency=1,
            checkpoint=checkpoint,
        )
        owner = await session.scalar(
            select(MicrosoftConnection.user_id).where(MicrosoftConnection.id == job.microsoft_connection_id)
        )
        if owner != job.user_id:
            return "cancelled", None
        if job.kind == SyncJobKind.NOTEBOOK_CONTENT:
            notebook = await session.get(Notebook, job.notebook_id)
            if not notebook or not notebook.sync_enabled or notebook.user_id != job.user_id:
                return "cancelled", None
            await NotebookRepository(session).update(
                job.notebook_id, NotebookUpdate(sync_status=NotebookSyncStatus.SYNCING)
            )
            await session.commit()
            latest = await service.sync_notebook_content(job.notebook_id)
            return "succeeded", latest

        notebooks = await service.discover_notebooks(job.microsoft_connection_id)
        for notebook in notebooks:
            if notebook.sync_enabled:
                await SyncJobRepository(session).enqueue(
                    kind=SyncJobKind.NOTEBOOK_CONTENT,
                    microsoft_connection_id=job.microsoft_connection_id,
                    user_id=job.user_id,
                    notebook_id=notebook.id,
                    source=SyncJobSource.AUTO,
                )
        await session.commit()
        return "succeeded", None


async def finish(job, outcome, latest=None, delay=0, reason=""):
    async with AsyncSessionLocal.begin() as session:
        await fence(session, job)
        jobs = SyncJobRepository(session)
        notebooks = NotebookRepository(session)
        if outcome == "succeeded":
            if job.notebook_id:
                # Changes since enqueue must still be visible on the next scan.
                await notebooks.update(job.notebook_id, _build_fresh_notebook_update(job.created_at, latest))
            await jobs.mark_succeeded(job.id)
        elif outcome == "cancelled":
            await jobs.mark_cancelled(job.id, "sync disabled or notebook unavailable")
        elif outcome == "yield" and job.generation < 100:
            await session.execute(
                update(SyncJob)
                .where(SyncJob.id == job.id)
                .values(
                    status=SyncJobStatus.PENDING,
                    attempts=SyncJob.attempts - 1,
                    next_run_at=func.now() + timedelta(seconds=max(1, delay)),
                    lease_expires_at=None,
                    last_error=None,
                )
            )
            return "yield"
        elif outcome == "failed" and job.attempts < job.max_attempts:
            await jobs.reschedule(job.id, reason, retry_delay_seconds(job.attempts))
            return "retry"
        else:
            await jobs.mark_failed(job.id, reason or "continuation limit reached")
            if job.notebook_id:
                await notebooks.update(job.notebook_id, NotebookUpdate(sync_status=NotebookSyncStatus.FAILED))
            outcome = "failed"
        await SyncOCRCheckpointRepository(session).delete_by_job_id(job.id)
        return outcome


def schedule(when):
    """A one-time wake-up with no payload data. Duplicate wakes are safe."""
    import boto3
    from botocore.config import Config

    scheduler = boto3.client(
        "scheduler", config=Config(connect_timeout=2, read_timeout=4, retries={"total_max_attempts": 2})
    )
    due = max(when, datetime.now(UTC) + timedelta(seconds=65)).astimezone(UTC)
    # One schedule per time slot, regardless of how many deliveries race.
    name = "wake-" + due.strftime("%Y%m%d%H%M%S")
    try:
        scheduler.create_schedule(
            GroupName=os.environ["SCHEDULE_GROUP"],
            Name=name,
            ActionAfterCompletion="DELETE",
            ScheduleExpression=due.strftime("at(%Y-%m-%dT%H:%M:%S)"),
            ScheduleExpressionTimezone="UTC",
            FlexibleTimeWindow={"Mode": "OFF"},
            Target={
                "Arn": os.environ["WORKER_ALIAS"],
                "RoleArn": os.environ["SCHEDULER_ROLE"],
                "Input": '{"action":"drain"}',
                "RetryPolicy": {"MaximumRetryAttempts": 2, "MaximumEventAgeInSeconds": 3600},
                "DeadLetterConfig": {"Arn": os.environ["FAILURE_QUEUE"]},
            },
        )
    except scheduler.exceptions.ConflictException:
        pass


async def next_wake():
    async with AsyncSessionLocal() as session:
        running = await session.scalar(
            select(func.min(SyncJob.lease_expires_at)).where(SyncJob.status == SyncJobStatus.RUNNING)
        )
        return running or await session.scalar(
            select(func.min(SyncJob.next_run_at)).where(SyncJob.status == SyncJobStatus.PENDING)
        )


async def drain(event, context):
    if event not in ({"action": "drain"}, {"action": "discover"}):
        raise ValueError("Unknown sync event")
    if os.environ.get("SYNC_ENABLED") != "true":
        return {"status": "paused"}
    if event["action"] == "discover":
        if os.environ.get("DISCOVERY_ENABLED") != "true":
            return {"status": "paused"}
        await enqueue_jobs(None)
    count = 0
    while context.get_remaining_time_in_millis() > RESERVE_MS + 75_000 and count < 10:
        job = await claim()
        if not job:
            break
        count += 1
        # Arrange recovery before touching Graph. A hard timeout skips Python finally blocks.
        await asyncio.to_thread(schedule, job.lease_expires_at + timedelta(seconds=1))
        seconds = (context.get_remaining_time_in_millis() - RESERVE_MS) / 1000
        latest, delay, reason = None, 0, ""
        deadline = asyncio.timeout(seconds)
        try:
            async with deadline:
                outcome, latest = await execute(job, deadline.when())
        except GraphDeferred as exc:
            outcome = "yield"
            delay = (exc.retry_at - datetime.now(UTC)).total_seconds() + 1
        except LostLease:
            break
        except Exception as exc:
            outcome = "yield" if deadline.expired() else "failed"
            reason = type(exc).__name__
        result = await finish(job, outcome, latest, delay, reason)
        print(json.dumps({"event": "sync_job", "result": result, "attempt": job.attempts}), flush=True)
    due = await next_wake()
    if due:
        await asyncio.to_thread(schedule, due + timedelta(seconds=1))
    return {"processed": count}
