from datetime import datetime, timedelta

from sqlalchemy import func, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import GraphBudget
from app.schemas import GraphBudgetState


class GraphBudgetRepository:
    """The caller keeps the transaction open from lock through save."""

    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def lock(self, connection_id: int) -> GraphBudgetState:
        query = select(GraphBudget).where(GraphBudget.connection_id == connection_id).with_for_update()
        row = await self.session.scalar(query)
        if row is None:
            # Two cold starts can see a new connection at the same time.
            await self.session.execute(
                insert(GraphBudget).values(connection_id=connection_id).on_conflict_do_nothing()
            )
            row = (await self.session.scalars(query)).one()
        return GraphBudgetState.model_validate(row, from_attributes=True)

    async def now(self) -> datetime:
        # Read the shared clock *after* any wait for the row lock.
        return (await self.session.scalars(select(func.clock_timestamp()))).one()

    async def save_starts(self, connection_id: int, starts: list[datetime]) -> None:
        await self.session.execute(
            update(GraphBudget).where(GraphBudget.connection_id == connection_id).values(starts=starts)
        )

    async def extend_cooldown(self, connection_id: int, duration: timedelta) -> datetime:
        statement = insert(GraphBudget).values(
            connection_id=connection_id, retry_at=func.clock_timestamp() + duration
        )
        statement = statement.on_conflict_do_update(
            index_elements=[GraphBudget.connection_id],
            set_={"retry_at": func.greatest(GraphBudget.retry_at, statement.excluded.retry_at)},
        ).returning(GraphBudget.retry_at)
        return (await self.session.scalars(statement)).one()
