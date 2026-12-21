"""Online-only Alembic environment. Reads TOMATO_DATABASE_URL."""

import asyncio

from alembic import context
from sqlalchemy import Connection, text
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.pool import NullPool

from shared.config import DatabaseSettings
from shared.models import Base

# Arbitrary constant. Two migration runs started together take turns instead of racing.
MIGRATION_LOCK_ID = 7_602_511


def run(connection: Connection) -> None:
    # Taken before Alembic reads the current revision, and held until the commit below.
    connection.execute(text("SELECT pg_advisory_xact_lock(:id)"), {"id": MIGRATION_LOCK_ID})
    context.configure(connection=connection, target_metadata=Base.metadata)
    with context.begin_transaction():
        context.run_migrations()


async def main() -> None:
    url = DatabaseSettings().database_url.get_secret_value()
    engine = create_async_engine(url, poolclass=NullPool, hide_parameters=True)
    async with engine.begin() as connection:
        await connection.run_sync(run)
    await engine.dispose()


if context.is_offline_mode():
    raise SystemExit("Offline SQL generation is not supported")
asyncio.run(main())
