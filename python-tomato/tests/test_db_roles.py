"""The services' database role: enough to serve requests, nothing to rewrite history or schema."""

import asyncio
from collections.abc import Callable

import asyncpg
import pytest
from sqlalchemy.engine import make_url

from shared.db_roles import APP_ROLE, grant
from tests.conftest import Gateway, Upstream, answer

PASSWORD = "test-only-app-role-password"  # the embedded server trusts loopback anyway


@pytest.fixture
def app_url(migrated_database: str) -> str:
    asyncio.run(grant(migrated_database, PASSWORD))
    url = make_url(migrated_database).set(username=APP_ROLE, password=PASSWORD)
    return url.render_as_string(hide_password=False)


def test_rights_follow_the_append_only_triggers(migrated_database: str) -> None:
    protected = asyncio.run(grant(migrated_database, PASSWORD))
    assert protected == sorted(
        [
            "audit_log",
            "eval_cases",
            "eval_datasets",
            "prompt_releases",
            "prompt_versions",
            "refunds",
            "usage_ledger",
        ]
    )
    assert asyncio.run(grant(migrated_database, PASSWORD)) == protected, "safe to run again"


def test_the_services_role_serves_and_bills_a_request(
    start: Callable[..., Gateway], upstream: Upstream, app_url: str
) -> None:
    upstream.reply = answer()
    gateway = start(TOMATO_DATABASE_URL=app_url)
    assert gateway.post(gateway.team()[0]).status_code == 200
    gateway.entries("reserved", "settled")


@pytest.mark.parametrize(
    "statement",
    [
        "UPDATE usage_ledger SET request_id = request_id",
        "DELETE FROM usage_ledger",
        "DELETE FROM audit_log",
        "UPDATE prompt_versions SET number = number",
        "DELETE FROM refunds",
        "TRUNCATE cache_entries",
        "UPDATE alembic_version SET version_num = version_num",
        "CREATE TABLE stolen (id int)",
        "ALTER TABLE teams ADD COLUMN extra int",
        "DROP TABLE teams",
        "DROP FUNCTION tomato_move",
    ],
)
def test_the_services_role_cannot_change_history_or_schema(app_url: str, statement: str) -> None:
    async def run() -> None:
        conn = await asyncpg.connect(app_url.replace("+asyncpg", "", 1))
        try:
            await conn.execute("DELETE FROM cache_entries")  # ordinary rows are fine
            with pytest.raises(asyncpg.InsufficientPrivilegeError):
                await conn.execute(statement)
        finally:
            await conn.close()

    asyncio.run(run())
