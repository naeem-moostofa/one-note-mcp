"""Read-only check of the runtime SQLAlchemy path through Neon.

Pipe the pooled DSN on stdin from the authenticated Neon CLI. Nothing prints
the DSN, query terms, row contents or account identifiers.
"""

import asyncio
import os
import sys
from pathlib import Path
from time import perf_counter
from urllib.parse import unquote, urlsplit

from dotenv import load_dotenv
from sqlalchemy import text


async def check():
    from app.core.database import engine

    try:
        for attempt in range(3):
            start = perf_counter()
            async with engine.connect() as conn:
                await conn.execution_options(isolation_level="SERIALIZABLE", postgresql_readonly=True)
                async with conn.begin():
                    assert await conn.scalar(text("SHOW transaction_read_only")) == "on"
                    assert await conn.scalar(text("SHOW lock_timeout")) == "10s"
                    assert await conn.scalar(text("SHOW idle_in_transaction_session_timeout")) == "2min"
                    assert (
                        await conn.scalar(text("SELECT count(*) FROM pg_extension WHERE extname='pg_trgm'"))
                        == 1
                    )
                    for i in range(3):
                        assert await conn.scalar(text("SELECT CAST(:value AS integer)"), {"value": i}) == i
                    rev = await conn.scalar(text("SELECT version_num FROM alembic_version"))
                    if rev not in ("f7b3d1e9a204", "9a5d1718e652", "8bf54e9cd261", "ca37d084e12b"):
                        raise ValueError("Unexpected schema revision")
                    active = await conn.scalar(
                        text("SELECT count(*) FROM sync_jobs WHERE status IN ('PENDING','RUNNING')")
                    )
            print(
                f"Read-only pooled connection {attempt + 1}: {perf_counter() - start:.2f}s, "
                f"revision {rev}, active jobs {active}"
            )
    finally:
        await engine.dispose()


def main():
    url = urlsplit(sys.stdin.read().strip())
    if (
        url.scheme not in {"postgres", "postgresql"}
        or not url.hostname
        or "-pooler." not in url.hostname
        or not url.hostname.endswith(".neon.tech")
        or not url.username
        or not url.password
        or not url.path.strip("/")
    ):
        raise ValueError("Expected a pooled Neon URL")
    load_dotenv(Path(__file__).parents[1] / ".env.example")
    os.environ.update(
        POSTGRES_HOST=url.hostname,
        POSTGRES_USER=unquote(url.username),
        POSTGRES_PASSWORD=unquote(url.password),
        POSTGRES_DB=unquote(url.path.lstrip("/")),
        POSTGRES_PORT=str(url.port or 5432),
        POSTGRES_TLS="true",
        POSTGRES_POOLED="true",
    )
    asyncio.run(check())


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        sys.exit(f"Neon check failed ({type(exc).__name__})")
