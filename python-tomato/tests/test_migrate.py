"""The release step that Compose runs before any service starts."""

import asyncio
import os
import subprocess
import sys

import asyncpg
from sqlalchemy.engine import make_url

from shared.db_roles import APP_ROLE
from shared.schema import known_revisions
from tests.conftest import BACKEND

PASSWORD = "test-only-app-role-password"


def release(database_url: str, **env: str) -> subprocess.CompletedProcess[str]:
    settings = {"TOMATO_DATABASE_URL": database_url, "TOMATO_APP_DB_PASSWORD": PASSWORD} | env
    clean = {k: v for k, v in os.environ.items() if not k.startswith("TOMATO_")}
    return subprocess.run(
        [sys.executable, "-m", "shared.migrate"],
        cwd=BACKEND,
        env=clean | settings,
        capture_output=True,
        text=True,
        timeout=120,
    )


def revision(database_url: str) -> str:
    async def read() -> str:
        conn = await asyncpg.connect(database_url.replace("+asyncpg", "", 1))
        try:
            value: str = await conn.fetchval("SELECT version_num FROM alembic_version")
            return value
        finally:
            await conn.close()

    return asyncio.run(read())


def test_a_new_database_is_migrated_and_the_services_role_made(empty_database: str) -> None:
    result = release(empty_database)
    assert result.returncode == 0, result.stderr
    assert revision(empty_database) == known_revisions()[0]
    assert APP_ROLE in result.stdout
    assert PASSWORD not in result.stdout + result.stderr


def test_the_refund_setup_runs_as_the_services_role(empty_database: str) -> None:
    assert release(empty_database).returncode == 0
    url = make_url(empty_database).set(username=APP_ROLE, password=PASSWORD)
    env = {k: v for k, v in os.environ.items() if not k.startswith("TOMATO_")} | {
        "TOMATO_DATABASE_URL": url.render_as_string(hide_password=False),
        "TOMATO_REFUND_API_KEY": "tmt_" + "test-only-refund-key-0123456789abcdefghij",
    }
    for _ in range(2):  # changes nothing the second time
        result = subprocess.run(
            [sys.executable, "-m", "apps.control.setup_refunds"],
            cwd=BACKEND,
            env=env,
            capture_output=True,
            text=True,
            timeout=60,
        )
        assert result.returncode == 0, result.stderr


def test_a_newer_schema_is_left_alone_for_a_rollback(migrated_database: str) -> None:
    async def move_ahead() -> None:
        conn = await asyncpg.connect(migrated_database.replace("+asyncpg", "", 1))
        try:
            await conn.execute("UPDATE alembic_version SET version_num = '9999_from_the_future'")
        finally:
            await conn.close()

    asyncio.run(move_ahead())
    result = release(migrated_database)
    assert result.returncode == 0, result.stderr
    assert "newer than this release" in result.stdout
    assert revision(migrated_database) == "9999_from_the_future"


def test_the_role_password_is_required(migrated_database: str) -> None:
    result = release(migrated_database, TOMATO_APP_DB_PASSWORD="short")
    assert result.returncode == 2
    assert "TOMATO_APP_DB_PASSWORD" in result.stderr
