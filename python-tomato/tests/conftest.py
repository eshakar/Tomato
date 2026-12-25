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
import httpx
import pytest
import uvicorn
from fastapi import FastAPI, Request
from redis import Redis
from sqlalchemy import insert, select
from sqlalchemy.ext.asyncio import create_async_engine
from starlette.responses import JSONResponse, Response, StreamingResponse

from apps.gateway.app import create_app
from devtools.embedded_postgres import embedded_postgres
from devtools.fake_redis import FakeRedisServer
from shared.billing import Limit, OverLimitError, Period, Reservation, TokenUsage, find_mismatches
from shared.catalog import Rates
from shared.config import GatewaySettings
from shared.keys import generate_key
from shared.models import ApiKey, Base, Team, UsageEntry
from shared.providers import HEALTH_PREFIX
from shared.teams import TeamConfig
from tests.platforms import platform, start_platform  # noqa: F401 - fixtures for every test

BACKEND = Path(__file__).resolve().parent.parent


def serve(
    app: FastAPI,
    lifespan: Literal["on", "off"] = "on",
    *,
    server_header: bool = True,
    certificate: Path | None = None,
) -> tuple[uvicorn.Server, str]:
    """Runs an app on a real local port, for behaviour that in-process calls cannot show."""
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    config = uvicorn.Config(
        app,
        log_level="error",
        lifespan=lifespan,
        server_header=server_header,
        ssl_certfile=certificate,  # the file holds the key as well
    )
    server = uvicorn.Server(config)
    threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True).start()
    deadline = time.monotonic() + 10
    while not server.started:
        assert time.monotonic() < deadline, "test server did not start"
        time.sleep(0.01)
    scheme = "https" if certificate else "http"
    return server, f"{scheme}://127.0.0.1:{sock.getsockname()[1]}"


# Port 9 (discard) on loopback: nothing listens there in tests.
CLOSED_PORT = "http://127.0.0.1:9/v1/"


@pytest.fixture(autouse=True)
def clean_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    """A developer's own settings must not change test results."""
    for name in list(os.environ):
        if name.startswith("TOMATO_") and not name.startswith("TOMATO_TEST_"):
            monkeypatch.delenv(name)
    for name in ("GROQ_API_KEY", "GEMINI_API_KEY"):
        monkeypatch.delenv(name, raising=False)
    # A test that forgets its stand-in provider gets a refused connection, never the real one.
    for name in ("TOMATO_GROQ_BASE_URL", "TOMATO_GEMINI_BASE_URL"):
        monkeypatch.setenv(name, CLOSED_PORT)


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
def redis_server_url(worker_id: str) -> Iterator[str]:
    """Real Redis when TOMATO_TEST_REDIS_URL is set (as in CI), otherwise a labelled FAKE."""
    if external := os.environ.get("TOMATO_TEST_REDIS_URL"):
        # Parallel workers share that server, so each one takes its own numbered database.
        number = int(worker_id.removeprefix("gw")) if worker_id.startswith("gw") else 0
        yield external.rsplit("/", 1)[0] + f"/{number}"
        return
    server = FakeRedisServer(("127.0.0.1", 0), server_type="redis")
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"redis://127.0.0.1:{server.server_address[1]}/0"
    server.shutdown()


@pytest.fixture
def redis_url(redis_server_url: str) -> str:
    """Without the provider health of earlier tests, whose failures could open a breaker here."""
    with Redis.from_url(redis_server_url) as redis:
        for key in redis.scan_iter(f"{HEALTH_PREFIX}:*"):
            redis.delete(key)
    return redis_server_url


@dataclass
class Upstream:
    """A scripted provider that records what it received and whether we hung up on it."""

    url: str = ""
    requests: list[dict[str, Any]] = field(default_factory=list)
    reply: Callable[[], Response] = lambda: JSONResponse({}, 500)
    disconnected: threading.Event = field(default_factory=threading.Event)
    gate: threading.Event | None = None  # replies wait for this, if set
    gate_model: str | None = None  # then only replies to this model wait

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
        if state.gate and state.gate_model in (None, state.requests[-1].get("model")):
            await asyncio.to_thread(state.gate.wait, 20)
        return state.reply()

    server, state.url = serve(app)
    yield state
    server.should_exit = True


def real_mode(upstream: Upstream) -> dict[str, str]:
    return {
        "TOMATO_PROVIDER_MODE": "real",
        "TOMATO_GROQ_BASE_URL": upstream.url,
        "TOMATO_GEMINI_BASE_URL": upstream.url,
        "GROQ_API_KEY": "canary-groq-key",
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

    async def settle(
        self, attempt_id: uuid.UUID, rates: Rates, usage: TokenUsage
    ) -> Decimal | None:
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


USAGE = {
    "prompt_tokens": 1_000,
    "completion_tokens": 50,
    "total_tokens": 1_050,
    "prompt_tokens_details": {"cached_tokens": 600, "cache_write_tokens": 300},
    "completion_tokens_details": {"reasoning_tokens": 20},
}


def answer(text: str = "ok", usage: Any = USAGE) -> Callable[[], Response]:
    choice = {"message": {"content": text}, "finish_reason": "stop"}
    return lambda: JSONResponse({"choices": [choice], "usage": usage})


def delta(text: str) -> dict[str, Any]:
    return {"choices": [{"delta": {"content": text}}]}


STOP = {"choices": [{"delta": {}, "finish_reason": "stop"}]}


@dataclass
class Gateway:
    url: str
    app: FastAPI
    database: str

    def _query(self, work: Callable[[Any], Any]) -> Any:
        async def run() -> Any:
            engine = create_async_engine(self.database)
            try:
                async with engine.begin() as db:
                    return await work(db)
            finally:
                await engine.dispose()

        return asyncio.run(run())

    def team(self, keys: int = 1, **config: Any) -> list[str]:
        """Returns the keys of a new team."""
        values = TeamConfig(**config).model_dump()

        async def create(db: Any) -> list[str]:
            row = insert(Team).values(name="t", kind="standard", **values).returning(Team.id)
            team_id = (await db.execute(row)).scalar_one()
            new = [generate_key() for _ in range(keys)]
            for key in new:
                fields = {"team_id": team_id, "prefix": key.prefix, "key_hash": key.key_hash}
                await db.execute(insert(ApiKey).values(**fields))
            return [key.secret for key in new]

        return list(self._query(create))

    def rows(self, model: type[Base]) -> list[Any]:
        table = model.__table__

        async def read(db: Any) -> list[Any]:
            query = select(table)
            if "id" in table.c:
                query = query.order_by(table.c.id)
            return list((await db.execute(query)).all())

        return list(self._query(read))

    def entries(self, *expected: str) -> list[Any]:
        """The ledger, once it has these entries. A client that left does not wait for it."""
        deadline = time.monotonic() + 8
        while True:
            rows = self.rows(UsageEntry)
            if [row.entry for row in rows] == list(expected) or time.monotonic() > deadline:
                assert [row.entry for row in rows] == list(expected)
                return rows
            time.sleep(0.05)

    def post(self, key: str, *, headers: Any = None, **body: Any) -> httpx.Response:
        body = {
            "model": "openai/gpt-oss-20b",
            "messages": [{"role": "user", "content": "hello"}],
        } | body
        headers = {"Authorization": f"Bearer {key}"} | (headers or {})
        path = f"{self.url}/v1/chat/completions"
        return httpx.post(path, json=body, headers=headers, timeout=20, trust_env=False)


def code(reply: httpx.Response) -> tuple[int, str]:
    return reply.status_code, reply.json()["error"]["code"]


@pytest.fixture
def start(
    monkeypatch: pytest.MonkeyPatch, migrated_database: str, redis_url: str, upstream: Upstream
) -> Iterator[Callable[..., Gateway]]:
    servers = []

    def run(**env: str) -> Gateway:
        defaults = real_mode(upstream) | {
            "TOMATO_DATABASE_URL": migrated_database,
            "TOMATO_REDIS_URL": redis_url,
            "TOMATO_PORT": "8000",
            # Slow test machines must not be mistaken for an unavailable Redis or database.
            "TOMATO_HEALTH_TIMEOUT_SECONDS": "5",
            "TOMATO_DEPENDENCY_TIMEOUT_SECONDS": "8",
            "TOMATO_CACHE_TIMEOUT_SECONDS": "5",
            "TOMATO_BREAKER_FAILURE_THRESHOLD": "1000",
        }
        for name, value in (defaults | env).items():
            monkeypatch.setenv(name, value)
        app = create_app(GatewaySettings())
        server, url = serve(app)
        servers.append(server)
        return Gateway(url, app, migrated_database)

    yield run

    async def compare() -> list[Any]:
        engine = create_async_engine(migrated_database)
        try:
            return list(await find_mismatches(engine))
        finally:
            await engine.dispose()

    mismatches = asyncio.run(compare())
    for server in servers:
        server.should_exit = True
    assert mismatches == [], "totals must always equal the ledger"


@pytest.fixture
def gateway(start: Callable[..., Gateway]) -> Gateway:
    return start()
