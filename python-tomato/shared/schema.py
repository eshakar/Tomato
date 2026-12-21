"""Compares the database's Alembic revision with the migrations shipped in this build."""

from enum import StrEnum
from functools import lru_cache
from pathlib import Path

from alembic.script import ScriptDirectory

MIGRATIONS_DIR = Path(__file__).resolve().parent.parent / "migrations"


class SchemaState(StrEnum):
    CURRENT = "current"
    BEHIND = "behind"
    AHEAD = "ahead"


@lru_cache(maxsize=1)
def known_revisions() -> tuple[str, frozenset[str]]:
    script = ScriptDirectory(str(MIGRATIONS_DIR))
    head = script.get_current_head()
    if head is None:
        raise RuntimeError("no migrations found")
    return head, frozenset(r.revision for r in script.walk_revisions())


def schema_state(database_revision: str | None) -> SchemaState:
    head, known = known_revisions()
    if database_revision == head:
        return SchemaState.CURRENT
    if database_revision is None or database_revision in known:
        return SchemaState.BEHIND
    # A revision this build does not know came from a newer one, as in a rolling deploy.
    # Migrations must therefore stay compatible with the previous release.
    return SchemaState.AHEAD
