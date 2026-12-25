"""The database role the services use, kept separate from the owner that runs migrations.

`grant` creates the role if needed, sets its password, and grants rights on every table that
exists now, so it runs after every migration (shared/migrate.py does both). The role cannot
change the schema, and tables protected by the append-only trigger get no UPDATE or DELETE at
all, so the trigger is a second line, not the only one.
"""

import asyncpg

APP_ROLE = "tomato_app"

# Tables guarded by tomato_refuse_change(), found from the triggers rather than listed here.
APPEND_ONLY = """
SELECT DISTINCT c.relname
FROM pg_trigger t
JOIN pg_class c ON c.oid = t.tgrelid
JOIN pg_proc p ON p.oid = t.tgfoid
JOIN pg_namespace n ON n.oid = c.relnamespace
WHERE p.proname = 'tomato_refuse_change' AND n.nspname = 'public' AND NOT t.tgisinternal
"""


async def grant(owner_url: str, password: str, role: str = APP_ROLE) -> list[str]:
    """Makes `role` able to run the services and nothing more. Returns the append-only tables."""
    conn = await asyncpg.connect(owner_url.replace("+asyncpg", "", 1))
    try:
        exists = await conn.fetchval("SELECT 1 FROM pg_roles WHERE rolname = $1", role)
        if not exists:
            try:
                await conn.execute(
                    await conn.fetchval("SELECT format('CREATE ROLE %I', $1::text)", role)
                )
            except asyncpg.DuplicateObjectError:
                pass  # made meanwhile by another migration run
        options = "LOGIN NOCREATEDB NOCREATEROLE NOINHERIT"
        # A hosted database's owner is not a superuser. It may not even name these three, and
        # cannot have given them away either, but a role that already has one is refused below.
        if await conn.fetchval("SELECT rolsuper FROM pg_roles WHERE rolname = current_user"):
            options += " NOSUPERUSER NOREPLICATION NOBYPASSRLS"
        statement = await conn.fetchval(
            f"SELECT format('ALTER ROLE %I {options} PASSWORD %L', $1::text, $2::text)",
            role,
            password,
        )
        await conn.execute(statement)
        if await conn.fetchval(
            "SELECT rolsuper OR rolreplication OR rolbypassrls FROM pg_roles WHERE rolname = $1",
            role,
        ):
            raise RuntimeError(f"{role} has more rights than the services may have")
        database = await conn.fetchval("SELECT current_database()")
        quoted = await conn.fetchval("SELECT format('%I', $1::text)", role)
        protected = sorted(row[0] for row in await conn.fetch(APPEND_ONLY))
        async with conn.transaction():
            await conn.execute(f'GRANT CONNECT, TEMPORARY ON DATABASE "{database}" TO {quoted}')
            await conn.execute(f"REVOKE CREATE ON SCHEMA public FROM {quoted}")
            await conn.execute(f"GRANT USAGE ON SCHEMA public TO {quoted}")
            await conn.execute(
                f"GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO {quoted}"
            )
            await conn.execute(f"GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public TO {quoted}")
            await conn.execute(
                f"REVOKE TRUNCATE, REFERENCES, TRIGGER ON ALL TABLES IN SCHEMA public FROM {quoted}"
            )
            await conn.execute(f"REVOKE INSERT, UPDATE, DELETE ON alembic_version FROM {quoted}")
            for table in protected:
                await conn.execute(f'REVOKE UPDATE, DELETE ON "{table}" FROM {quoted}')
        return protected
    finally:
        await conn.close()
