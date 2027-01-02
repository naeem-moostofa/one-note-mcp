from sqlalchemy import func, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import GraphBudget
from app.schemas import GraphBudgetResponse, GraphBudgetUpdate


class GraphBudgetRepository:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def create(self, microsoft_connection_id: int) -> None:
        """Leave the existing row intact if another transaction created it first."""
        await self.session.execute(
            insert(GraphBudget)
            .values(microsoft_connection_id=microsoft_connection_id)
            .on_conflict_do_nothing(index_elements=[GraphBudget.microsoft_connection_id])
        )

    async def get_by_microsoft_connection_id(
        self, microsoft_connection_id: int, *, for_update: bool = False
    ) -> GraphBudgetResponse | None:
        query = select(GraphBudget.starts, GraphBudget.retry_at).where(
            GraphBudget.microsoft_connection_id == microsoft_connection_id
        )
        if for_update:
            query = query.with_for_update()
        # Evaluate the database clock after any wait for the row lock.
        statement = select(query.subquery(), func.clock_timestamp().label("checked_at"))
        row = (await self.session.execute(statement)).mappings().one_or_none()
        return GraphBudgetResponse.model_validate(row) if row is not None else None

    async def update(self, microsoft_connection_id: int, data: GraphBudgetUpdate) -> None:
        await self.session.execute(
            update(GraphBudget)
            .where(GraphBudget.microsoft_connection_id == microsoft_connection_id)
            .values(**data.model_dump(exclude_unset=True))
        )
