"""Embedded PostgreSQL with pgvector. Trust authentication on loopback: local use only."""

import contextlib
from collections.abc import Iterator
from pathlib import Path

import pixeltable_pgserver as pgserver


@contextlib.contextmanager
def embedded_postgres(data_dir: Path) -> Iterator[str]:
    data_dir.mkdir(parents=True, exist_ok=True)
    server = pgserver.get_server(data_dir, cleanup_mode="stop")
    try:
        yield str(server.get_uri()).replace("postgresql://", "postgresql+asyncpg://", 1)
    finally:
        server.cleanup()
