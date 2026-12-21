import asyncpg
import pytest

from shared.schema import SchemaState, known_revisions, schema_state
from tests.conftest import alembic


async def query(url: str, sql: str) -> object:
    conn = await asyncpg.connect(url.replace("+asyncpg", "", 1))
    try:
        return await conn.fetchval(sql)
    finally:
        await conn.close()


@pytest.mark.integration
async def test_empty_database_migrates_up_down_and_up_again(empty_database: str) -> None:
    has_vector = "SELECT count(*) FROM pg_extension WHERE extname = 'vector'"
    assert await query(empty_database, has_vector) == 0
    for command, target, expected in (
        ("upgrade", "head", 1),
        ("downgrade", "base", 0),
        ("upgrade", "head", 1),
        ("upgrade", "head", 1),
    ):
        result = alembic(empty_database, command, target)
        assert result.returncode == 0, result.stderr
        assert await query(empty_database, has_vector) == expected
    distance = await query(empty_database, "SELECT '[1,0]'::vector <=> '[0,1]'::vector")
    assert distance == 1.0


def test_schema_state_blocks_old_schemas_but_allows_rolling_deploys() -> None:
    head, _ = known_revisions()
    assert schema_state(head) is SchemaState.CURRENT
    assert schema_state(None) is SchemaState.BEHIND
    assert schema_state("from-a-newer-build") is SchemaState.AHEAD
