from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import SyncJob, SyncJobStatus, SyncOCRCheckpoint


class SyncOCRCheckpointRepository:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def get_result(self, job_id: int, page_id: int, digest: str) -> str | None:
        return await self.session.scalar(
            select(SyncOCRCheckpoint.result).where(
                SyncOCRCheckpoint.job_id == job_id,
                SyncOCRCheckpoint.page_id == page_id,
                SyncOCRCheckpoint.digest == digest,
            )
        )

    async def create(self, job_id: int, page_id: int, digest: str, result: str) -> None:
        self.session.add(SyncOCRCheckpoint(job_id=job_id, page_id=page_id, digest=digest, result=result))

    async def delete_by_job_and_page(self, job_id: int, page_id: int) -> None:
        await self.session.execute(
            delete(SyncOCRCheckpoint).where(
                SyncOCRCheckpoint.job_id == job_id, SyncOCRCheckpoint.page_id == page_id
            )
        )

    async def delete_by_job_id(self, job_id: int) -> None:
        await self.session.execute(delete(SyncOCRCheckpoint).where(SyncOCRCheckpoint.job_id == job_id))

    async def delete_by_job_statuses(self, statuses: list[SyncJobStatus]) -> None:
        job_ids = select(SyncJob.id).where(SyncJob.status.in_(statuses))
        await self.session.execute(delete(SyncOCRCheckpoint).where(SyncOCRCheckpoint.job_id.in_(job_ids)))
