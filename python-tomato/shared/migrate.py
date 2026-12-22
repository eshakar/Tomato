"""The release step, run once before the services start, as the database owner:

    python -m shared.migrate

It applies new migrations, then gives the services' role its rights (shared/db_roles.py). An
older release started again to roll back finds a schema it does not know. It leaves that schema
as it is: migrations stay compatible with the previous release, and going back down is a
separate, deliberate step after a backup (`alembic downgrade`).
"""

import asyncio
import os
import sys

import asyncpg
from alembic import command
from alembic.config import Config

from shared.config import DatabaseSettings, read_secret_file
from shared.db_roles import APP_ROLE, grant
from shared.schema import MIGRATIONS_DIR, SchemaState, schema_state

ROLE_SETTING = "TOMATO_APP_DB_PASSWORD"


async def database_revision(url: str) -> str | None:
    conn = await asyncpg.connect(url.replace("+asyncpg", "", 1))
    try:
        if not await conn.fetchval("SELECT to_regclass('public.alembic_version') IS NOT NULL"):
            return None
        value: str | None = await conn.fetchval("SELECT version_num FROM alembic_version")
        return value
    finally:
        await conn.close()


def main() -> int:
    password = read_secret_file(ROLE_SETTING) or os.environ.get(ROLE_SETTING, "")
    if len(password) < 16:
        print(
            f"{ROLE_SETTING} or {ROLE_SETTING}_FILE must give at least 16 characters",
            file=sys.stderr,
        )
        return 2
    url = DatabaseSettings().database_url.get_secret_value()
    revision = asyncio.run(database_revision(url))
    if schema_state(revision) is SchemaState.AHEAD:
        print(f"schema {revision} is newer than this release; left as it is", flush=True)
    else:
        config = Config(str(MIGRATIONS_DIR.parent / "alembic.ini"))
        config.set_main_option("script_location", str(MIGRATIONS_DIR))
        command.upgrade(config, "head")
        print(f"schema migrated from {revision or 'nothing'}", flush=True)
    protected = asyncio.run(grant(url, password))
    print(f"{APP_ROLE}: rights granted; no update or delete on {', '.join(protected)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
