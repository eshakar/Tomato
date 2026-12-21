import asyncio
import os
import subprocess
import sys
import threading
import uuid
from collections.abc import Iterator
from pathlib import Path

import asyncpg
import pytest
from fakeredis import TcpFakeServer

from devtools.embedded_postgres import embedded_postgres

BACKEND = Path(__file__).resolve().parent.parent


@pytest.fixture(autouse=True)
def clean_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    """A developer's own settings must not change test results."""
    for name in list(os.environ):
        if name.startswith("TOMATO_") and not name.startswith("TOMATO_TEST_"):
            monkeypatch.delenv(name)
    for name in ("OPENAI_API_KEY", "GEMINI_API_KEY"):
        monkeypatch.delenv(name, raising=False)


@pytest.fixture(scope="session")
def postgres_admin_url(tmp_path_factory: pytest.TempPathFactory) -> Iterator[str]:
    if external := os.environ.get("TOMATO_TEST_DATABASE_URL"):
        yield external
        return
    with embedded_postgres(tmp_path_factory.mktemp("pg")) as url:
        yield url


def _execute(url: str, sql: str) -> None:
    async def run() -> None:
        conn = await asyncpg.connect(url.replace("+asyncpg", "", 1))
        try:
            await conn.execute(sql)
        finally:
            await conn.close()

    asyncio.run(run())


@pytest.fixture
def empty_database(postgres_admin_url: str) -> Iterator[str]:
    """A brand-new database with no tables, dropped afterwards."""
    name = f"tomato_test_{uuid.uuid4().hex[:12]}"
    _execute(postgres_admin_url, f"CREATE DATABASE {name}")
    try:
        yield postgres_admin_url.rsplit("/", 1)[0] + f"/{name}"
    finally:
        _execute(postgres_admin_url, f"DROP DATABASE {name} WITH (FORCE)")


def alembic(database_url: str, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-m", "alembic", *args],
        cwd=BACKEND,
        env=os.environ | {"TOMATO_DATABASE_URL": database_url},
        capture_output=True,
        text=True,
        timeout=60,
    )


@pytest.fixture(scope="session")
def template_database(postgres_admin_url: str) -> Iterator[str]:
    """Migrated once per worker. Tests get copies, which is far quicker than migrating each."""
    name = f"tomato_template_{uuid.uuid4().hex[:12]}"
    _execute(postgres_admin_url, f"CREATE DATABASE {name}")
    try:
        result = alembic(postgres_admin_url.rsplit("/", 1)[0] + f"/{name}", "upgrade", "head")
        assert result.returncode == 0, result.stderr
        yield name
    finally:
        _execute(postgres_admin_url, f"DROP DATABASE {name} WITH (FORCE)")


@pytest.fixture
def migrated_database(postgres_admin_url: str, template_database: str) -> Iterator[str]:
    name = f"tomato_test_{uuid.uuid4().hex[:12]}"
    _execute(postgres_admin_url, f"CREATE DATABASE {name} TEMPLATE {template_database}")
    try:
        yield postgres_admin_url.rsplit("/", 1)[0] + f"/{name}"
    finally:
        _execute(postgres_admin_url, f"DROP DATABASE {name} WITH (FORCE)")


@pytest.fixture(scope="session")
def redis_url(worker_id: str) -> Iterator[str]:
    """Real Redis when TOMATO_TEST_REDIS_URL is set (as in CI), otherwise a labelled FAKE."""
    if external := os.environ.get("TOMATO_TEST_REDIS_URL"):
        # Parallel workers share that server, so each one takes its own numbered database.
        number = int(worker_id.removeprefix("gw")) if worker_id.startswith("gw") else 0
        yield external.rsplit("/", 1)[0] + f"/{number}"
        return
    server = TcpFakeServer(("127.0.0.1", 0), server_type="redis")
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"redis://127.0.0.1:{server.server_address[1]}/0"
    server.shutdown()
