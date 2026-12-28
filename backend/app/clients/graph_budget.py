"""Transaction-scoped per-connection Graph budget across API and worker copies."""

from datetime import timedelta

from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert

from app.core.config import settings
from app.core.database import AsyncSessionLocal
from app.core.exceptions import AppError
from app.models import GraphBudget


class GraphDeferred(AppError):
    status_code = 429

    def __init__(self, retry_at):
        self.retry_at = retry_at
        super().__init__("OneNote rate limit reached. Retry later.")


async def reserve(connection_id: int, *, cooldown: float | None = None) -> None:
    async with AsyncSessionLocal() as session:
        await session.execute(
            insert(GraphBudget).values(connection_id=connection_id).on_conflict_do_nothing()
        )
        row = await session.get(GraphBudget, connection_id, with_for_update=True)
        now = await session.scalar(select(func.clock_timestamp()))
        if cooldown is not None:
            row.retry_at = max(row.retry_at or now, now + timedelta(seconds=max(1, cooldown)))
            await session.commit()
            raise GraphDeferred(row.retry_at)
        starts = [t for t in row.starts if t > now - timedelta(hours=1)]
        allowed_at = max(now, row.retry_at or now)
        for limit, window in (
            (settings.SYNC_GRAPH_RATE_PER_MINUTE, 60),
            (settings.SYNC_GRAPH_RATE_PER_HOUR, 3600),
        ):
            if len(starts) >= limit:
                allowed_at = max(allowed_at, starts[-limit] + timedelta(seconds=window))
        if allowed_at > now:
            raise GraphDeferred(allowed_at)
        row.starts = starts + [now]
        await session.commit()
