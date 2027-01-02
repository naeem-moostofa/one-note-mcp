"""One rolling-window policy for Lambda and the single-process development tools."""

import asyncio
import random
from datetime import UTC, datetime, timedelta

from app.clients.graph_client import GraphClient
from app.core.config import settings
from app.core.database import AsyncSessionLocal
from app.core.exceptions import GraphDeferred
from app.repositories.graph_budget_repository import GraphBudgetRepository
from app.schemas import GraphBudgetResponse, GraphBudgetState, GraphBudgetUpdate

_MINUTE = timedelta(minutes=1)
_HOUR = timedelta(hours=1)


def _reserve(state: GraphBudgetState, now: datetime) -> datetime | None:
    """Append one start if allowed, otherwise return the latest blocking deadline."""
    allowed_at = max(now, state.retry_at or now)
    for limit, window in (
        (settings.SYNC_GRAPH_RATE_PER_MINUTE, _MINUTE),
        (settings.SYNC_GRAPH_RATE_PER_HOUR, _HOUR),
    ):
        # Starts are chronological. The Nth most recent must fall outside this window.
        if len(state.starts) >= limit:
            allowed_at = max(allowed_at, state.starts[-limit] + window)
    if allowed_at > now:
        return allowed_at
    # Expired starts cannot block a request. Only prune when recording a new one.
    cutoff = now - _HOUR
    state.starts = [start for start in state.starts if start > cutoff]
    state.starts.append(now)
    return None


async def _get_locked_budget(
    budgets: GraphBudgetRepository, microsoft_connection_id: int
) -> GraphBudgetResponse:
    state = await budgets.get_by_microsoft_connection_id(microsoft_connection_id, for_update=True)
    if state is None:
        # Concurrent cold starts can both see a missing row. Always read the winner's state.
        await budgets.create(microsoft_connection_id)
        state = await budgets.get_by_microsoft_connection_id(microsoft_connection_id, for_update=True)
        if state is None:
            raise RuntimeError("Graph budget unavailable after creation")
    return state


class SharedGraphRateLimiter:
    """Each attempt commits independently of the notebook transaction, before HTTP."""

    async def acquire(self, microsoft_connection_id: int) -> None:
        async with AsyncSessionLocal.begin() as session:
            budgets = GraphBudgetRepository(session)
            state = await _get_locked_budget(budgets, microsoft_connection_id)
            retry_at = _reserve(state, state.checked_at)
            if retry_at is not None:
                raise GraphDeferred(retry_at)
            await budgets.update(microsoft_connection_id, GraphBudgetUpdate(starts=state.starts))

    async def throttle(self, microsoft_connection_id: int, retry_after: float) -> None:
        async with AsyncSessionLocal.begin() as session:
            budgets = GraphBudgetRepository(session)
            state = await _get_locked_budget(budgets, microsoft_connection_id)
            retry_at = state.checked_at + timedelta(seconds=retry_after or 60)
            if state.retry_at is not None and state.retry_at >= retry_at:
                retry_at = state.retry_at
            else:
                await budgets.update(microsoft_connection_id, GraphBudgetUpdate(retry_at=retry_at))
        # Raise outside the transaction so the cooldown survives the deferral.
        raise GraphDeferred(retry_at)


class _LocalBudget(GraphBudgetState):
    last_throttle: datetime | None = None
    level: int = 0


class LocalGraphRateLimiter:
    """Local scripts can wait in-process and need no database writes."""

    def __init__(self) -> None:
        self._budgets: dict[int, _LocalBudget] = {}

    def _budget_for(self, microsoft_connection_id: int, now: datetime) -> _LocalBudget:
        if microsoft_connection_id not in self._budgets:
            # Evict idle connections only when adding a new one.
            cutoff = now - _HOUR
            self._budgets = {
                key: state for key, state in self._budgets.items()
                if (state.starts and state.starts[-1] > cutoff)
                or (state.retry_at and state.retry_at > now)
            }
            self._budgets[microsoft_connection_id] = _LocalBudget()
        return self._budgets[microsoft_connection_id]

    async def acquire(self, microsoft_connection_id: int) -> None:
        while True:
            now = datetime.now(UTC)
            state = self._budget_for(microsoft_connection_id, now)
            # No await between checking and recording on the local event loop.
            retry_at = _reserve(state, now)
            if retry_at is None:
                # Pace local waiters so a cooldown cannot release them all at once.
                state.retry_at = now + _MINUTE / settings.SYNC_GRAPH_RATE_PER_MINUTE
                return
            await asyncio.sleep((retry_at - now).total_seconds())

    async def throttle(self, microsoft_connection_id: int, retry_after: float) -> None:
        state = self._budgets[microsoft_connection_id]
        now = datetime.now(UTC)
        if state.last_throttle is None or now - state.last_throttle > timedelta(minutes=2):
            state.level = 0
        backoff = min(60, 2 ** state.level) + random.random()
        state.level = min(state.level + 1, 6)
        state.last_throttle = now
        until = now + timedelta(seconds=max(backoff, retry_after))
        state.retry_at = max(state.retry_at or now, until)


_local_limiter = LocalGraphRateLimiter()


def create_graph_client() -> GraphClient:
    limiter = SharedGraphRateLimiter() if settings.LAMBDA_COMPONENT else _local_limiter
    return GraphClient(limiter=limiter)
