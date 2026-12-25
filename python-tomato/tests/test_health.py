import asyncio
import contextlib
import time
from collections.abc import AsyncIterator

import httpx
import pytest
from fastapi import FastAPI
from redis.asyncio import Redis

from apps.control.app import create_app
from shared.config import ControlSettings
from shared.contracts import CheckState, Heartbeat, ServiceName
from shared.heartbeat import heartbeat_key
from tests.conftest import serve

pytestmark = pytest.mark.integration
DEAD_DATABASE = "postgresql+asyncpg://canary-user:canary-secret@127.0.0.1:1/db"
DEAD_REDIS = "redis://:canary-secret@127.0.0.1:1/0"


def configure(monkeypatch: pytest.MonkeyPatch, database: str, redis: str) -> ControlSettings:
    monkeypatch.setenv("TOMATO_DATABASE_URL", database)
    monkeypatch.setenv("TOMATO_REDIS_URL", redis)
    monkeypatch.setenv("TOMATO_PORT", "8000")
    # A beat expires after three missed ones. At 0.1 s, one beat late by 0.3 s on a busy CI
    # runner made a ready process read as failed (CI run 51314143106). No test here waits for
    # a beat to expire, so a slower beat costs nothing.
    monkeypatch.setenv("TOMATO_HEARTBEAT_INTERVAL_SECONDS", "1")
    monkeypatch.setenv("TOMATO_ADMIN_TOKEN", "t" * 32)
    return ControlSettings()


@contextlib.asynccontextmanager
async def running(app: FastAPI) -> AsyncIterator[httpx.AsyncClient]:
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url="http://test") as client,
    ):
        yield client


@pytest.fixture
async def redis(redis_url: str) -> AsyncIterator[Redis]:
    client: Redis = Redis.from_url(redis_url, decode_responses=True)
    keys = [heartbeat_key(n) for n in ServiceName]
    await client.delete(*keys)
    yield client
    await client.delete(*keys)
    await client.aclose()


async def beat(redis: Redis, service: ServiceName, ready: bool = True) -> None:
    now = "2026-01-01T00:00:00Z"
    value = Heartbeat.model_validate({"service": service, "ready": ready, "sent_at": now})
    await redis.set(heartbeat_key(service), value.model_dump_json(), px=30_000)


async def wait_until_ready(redis: Redis, service: ServiceName, seconds: float = 15) -> None:
    """A process's first beat can say "not ready", for example when a database check is slow
    on a busy machine. Wait for one that says ready."""
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        raw = await redis.get(heartbeat_key(service))
        if raw and Heartbeat.model_validate_json(raw).ready:
            return
        await asyncio.sleep(0.05)
    pytest.fail(f"{service.value} did not report itself ready within {seconds} s")


async def test_status_is_ok_only_when_every_process_reports(
    monkeypatch: pytest.MonkeyPatch, migrated_database: str, redis_url: str, redis: Redis
) -> None:
    app = create_app(configure(monkeypatch, migrated_database, redis_url))
    async with running(app) as client:
        await wait_until_ready(redis, ServiceName.CONTROL)  # control publishes its own
        alone = await client.get("/api/health")
        assert alone.status_code == 503
        assert alone.headers["cache-control"] == "no-store"
        states = {s["name"]: s["state"] for s in alone.json()["services"]}
        expected = {n.value: "ok" if n == "control" else "failed" for n in ServiceName}
        assert states == expected, alone.json()["services"]

        others = [n for n in ServiceName if n is not ServiceName.CONTROL]
        for name in others:
            await beat(redis, name)
        healthy = await client.get("/api/health")
        assert (healthy.status_code, healthy.json()["status"]) == (200, "ok")
        assert healthy.json()["not_implemented"] == [], "every planned feature is built"

        await beat(redis, others[0], ready=False)
        assert (await client.get("/api/health")).status_code == 503
    assert not await redis.exists(heartbeat_key(ServiceName.CONTROL)), "not removed on shutdown"


async def test_unmigrated_database_is_alive_but_not_ready(
    monkeypatch: pytest.MonkeyPatch, empty_database: str, redis_url: str
) -> None:
    app = create_app(configure(monkeypatch, empty_database, redis_url))
    async with running(app) as client:
        assert (await client.get("/healthz")).status_code == 200
        ready = await client.get("/readyz")
        assert ready.status_code == 503
        checks = {c["name"]: c for c in ready.json()["checks"]}
        assert checks["postgres"]["detail"] == "Migrations not applied"
        assert checks["redis"]["state"] == CheckState.OK


async def test_unreachable_dependencies_fail_quickly_without_leaking(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    app = create_app(configure(monkeypatch, DEAD_DATABASE, DEAD_REDIS))
    async with running(app) as client:
        started = time.monotonic()
        response = await client.get("/api/health")
        assert time.monotonic() - started < 6
        assert (await client.get("/healthz")).status_code == 200
    assert response.status_code == 503
    assert {c["state"] for c in response.json()["dependencies"]} == {"failed"}
    assert {s["state"] for s in response.json()["services"]} == {"unknown"}
    assert "canary" not in response.text
    assert "canary" not in " ".join(r.getMessage() for r in caplog.records)


async def test_a_paused_service_is_asked_instead_of_waiting_for_its_heartbeat(
    monkeypatch: pytest.MonkeyPatch, migrated_database: str, redis_url: str, redis: Redis
) -> None:
    ready = FastAPI()

    @ready.get("/readyz")
    async def readyz() -> None: ...

    server, url = serve(ready)
    monkeypatch.setenv("TOMATO_GATEWAY_URL", f"{url}/")
    monkeypatch.setenv("TOMATO_REFUND_AGENT_URL", "http://127.0.0.1:9")  # nothing listens
    try:
        app = create_app(configure(monkeypatch, migrated_database, redis_url))
        async with running(app) as client:
            services = (await client.get("/api/health")).json()["services"]
        found = {service["name"]: service["state"] for service in services}
        assert (found["gateway"], found["refund-agent"]) == ("ok", "failed"), services
    finally:
        server.should_exit = True
