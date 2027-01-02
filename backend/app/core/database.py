from collections.abc import AsyncGenerator

from sqlalchemy import event
from sqlalchemy.pool import NullPool
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.core.config import settings

_connect_args = settings.postgres_connect_args()
if not settings.POSTGRES_POOLED:
    _connect_args["server_settings"] = {
        "lock_timeout": "10000", "idle_in_transaction_session_timeout": "120000",
    }

engine = create_async_engine(
    settings.database_url,
    connect_args=_connect_args,
    hide_parameters=True,
    **({"poolclass": NullPool} if settings.POSTGRES_POOLED else {}),
)

if settings.POSTGRES_POOLED:
    # Transaction poolers cannot retain session settings across transactions.
    @event.listens_for(engine.sync_engine, "begin")
    def _set_timeouts(connection):
        connection.exec_driver_sql(
            "SELECT set_config('lock_timeout', '10000', true), "
            "set_config('idle_in_transaction_session_timeout', '120000', true)"
        )


AsyncSessionLocal = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)


async def get_session() -> AsyncGenerator[AsyncSession, None]:
    async with AsyncSessionLocal() as session:
        try:
            yield session
            await session.commit()
        except Exception:
            await session.rollback()
            raise
