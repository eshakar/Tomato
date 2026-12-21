import asyncio
import json
import os
import socket
import subprocess
import sys
import threading
import time
import uuid
from collections.abc import AsyncIterator, Callable, Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any, Literal
from zoneinfo import ZoneInfo

import asyncpg
import pytest
import uvicorn
from fakeredis import TcpFakeServer
from fastapi import FastAPI, Request
from starlette.responses import JSONResponse, Response, StreamingResponse

from devtools.embedded_postgres import embedded_postgres
from shared.billing import Limit, OverLimitError, Period, Reservation, TokenUsage

BACKEND = Path(__file__).resolve().parent.parent


def serve(app: FastAPI, lifespan: Literal["on", "off"] = "on") -> tuple[uvicorn.Server, str]:
    """Runs an app on a real local port, for behaviour that in-process calls cannot show."""
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    server = uvicorn.Server(uvicorn.Config(app, log_level="error", lifespan=lifespan))
    threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True).start()
    deadline = time.monotonic() + 10
    while not server.started:
        assert time.monotonic() < deadline, "test server did not start"
        time.sleep(0.01)
    return server, f"http://127.0.0.1:{sock.getsockname()[1]}"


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


@dataclass
class Upstream:
    """A scripted provider that records what it received and whether we hung up on it."""

    url: str = ""
    requests: list[dict[str, Any]] = field(default_factory=list)
    reply: Callable[[], Response] = lambda: JSONResponse({}, 500)
    disconnected: threading.Event = field(default_factory=threading.Event)
    gate: threading.Event | None = None  # replies wait for this, if set

    def stream(self, *events: Any, then_hang: bool = False) -> None:
        async def body() -> AsyncIterator[str]:
            try:
                for event in events:
                    yield event if isinstance(event, str) else f"data: {json.dumps(event)}\n\n"
                if then_hang:
                    await asyncio.sleep(30)
            except asyncio.CancelledError:
                self.disconnected.set()
                raise

        self.reply = lambda: StreamingResponse(body(), media_type="text/event-stream")


@pytest.fixture
def upstream() -> Iterator[Upstream]:
    app = FastAPI()
    state = Upstream()

    @app.post("/chat/completions", response_model=None)
    async def completions(request: Request) -> Response:
        state.requests.append(await request.json())
        if state.requests[-1].get("stop") == "hang":
            while not await request.is_disconnected():  # noqa: ASYNC110
                await asyncio.sleep(0.02)
            state.disconnected.set()
        if state.gate:
            await asyncio.to_thread(state.gate.wait, 20)
        return state.reply()

    server, state.url = serve(app)
    yield state
    server.should_exit = True


def real_mode(upstream: Upstream) -> dict[str, str]:
    return {
        "TOMATO_PROVIDER_MODE": "real",
        "TOMATO_OPENAI_BASE_URL": upstream.url,
        "TOMATO_GEMINI_BASE_URL": upstream.url,
        "OPENAI_API_KEY": "canary-openai-key",
        "GEMINI_API_KEY": "canary-gemini-key",
    }


@dataclass
class FreeLedger:
    """Records attempts without a database, and refuses only the models it is told to."""

    refuse: set[str] = field(default_factory=set)
    events: list[tuple[str, str]] = field(default_factory=list)
    models: dict[uuid.UUID, str] = field(default_factory=dict)
    clock: Callable[[], datetime] = lambda: datetime.now(UTC)

    def period(self) -> Period:
        return Period.at(self.clock(), ZoneInfo("UTC"))

    async def reserve(self, wanted: Reservation) -> None:
        if wanted.model in self.refuse:
            raise OverLimitError(Limit.BUDGET, cap=Decimal(5), left=Decimal(1), needed=Decimal(2))
        self.models[wanted.id] = wanted.model
        self.events.append((wanted.model, "reserved"))

    async def settle(self, attempt_id: uuid.UUID, usage: TokenUsage) -> Decimal | None:
        self.events.append((self.models[attempt_id], "settled"))
        return Decimal(1)

    async def release(self, attempt_id: uuid.UUID, reason: str) -> bool:
        self.events.append((self.models[attempt_id], "released"))
        return True

    async def mark_pending(self, attempt_id: uuid.UUID, reason: str) -> bool:
        self.events.append((self.models[attempt_id], "pending"))
        return True

    async def reconcile(self) -> dict[str, int]:
        return {}
