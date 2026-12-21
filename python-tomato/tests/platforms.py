"""The control API and the gateway in one process, on one database."""

import asyncio
import contextlib
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass
from typing import Any

import asyncpg
import httpx
import pytest
from fastapi import FastAPI

from apps.control.app import create_app as create_control
from apps.gateway.app import create_app as create_gateway
from apps.gateway.directory import TeamDirectory
from shared.config import ControlSettings, GatewaySettings

ADMIN_TOKEN = "test-admin-token-" + "a" * 32
PROBE = "/v1/tomato/probe"


def bearer(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


@dataclass
class Platform:
    public: httpx.AsyncClient  # control API without credentials
    admin: httpx.AsyncClient
    gateway: httpx.AsyncClient
    directory: TeamDirectory
    database: str

    async def team(self, **config: Any) -> tuple[str, dict[str, Any]]:
        """Creates a team with one key. Returns its admin URL and the issued key."""
        created = await self.admin.post("/api/admin/teams", json={"name": "t", "config": config})
        assert created.status_code == 201, created.text
        url = f"/api/admin/teams/{created.json()['id']}"
        issued = await self.admin.post(f"{url}/keys")
        assert issued.status_code == 201, issued.text
        return url, issued.json()

    async def probe(self, secret: str) -> httpx.Response:
        return await self.gateway.get(PROBE, headers=bearer(secret))

    async def sql(self, statement: str, *args: object) -> Any:
        conn = await asyncpg.connect(self.database.replace("+asyncpg", "", 1))
        try:
            return await conn.fetchval(statement, *args)
        finally:
            await conn.close()


async def eventually(condition: Callable[[], Awaitable[bool]], limit: float = 5) -> None:
    deadline = time.monotonic() + limit
    while not await condition():
        assert time.monotonic() < deadline, "condition was not met in time"
        await asyncio.sleep(0.02)


@pytest.fixture
async def start_platform(
    monkeypatch: pytest.MonkeyPatch, migrated_database: str, redis_url: str
) -> AsyncIterator[Callable[..., Awaitable[Platform]]]:
    async with contextlib.AsyncExitStack() as stack:

        async def client(app: FastAPI, **headers: str) -> httpx.AsyncClient:
            transport = httpx.ASGITransport(app, raise_app_exceptions=False)
            return await stack.enter_async_context(
                httpx.AsyncClient(transport=transport, base_url="http://test", headers=headers)
            )

        async def run(**overrides: str) -> Platform:
            env = {
                "TOMATO_DATABASE_URL": migrated_database,
                "TOMATO_REDIS_URL": redis_url,
                "TOMATO_PORT": "8000",
                "TOMATO_ADMIN_TOKEN": ADMIN_TOKEN,
                "TOMATO_EVAL_ENABLED": "true",
                # Long, so a passing test proves invalidation rather than expiry.
                "TOMATO_CONFIG_CACHE_TTL_SECONDS": "60",
            }
            for name, value in (env | overrides).items():
                monkeypatch.setenv(name, value)
            control, gateway = create_control(ControlSettings()), create_gateway(GatewaySettings())
            for app in (control, gateway):
                await stack.enter_async_context(app.router.lifespan_context(app))
            directory: TeamDirectory = gateway.state.directory

            async def listening() -> bool:
                return directory.listening

            await eventually(listening, 20)  # setup, on a busy machine
            return Platform(
                public=await client(control),
                admin=await client(control, **bearer(ADMIN_TOKEN)),
                gateway=await client(gateway),
                directory=directory,
                database=migrated_database,
            )

        yield run


@pytest.fixture
async def platform(start_platform: Callable[..., Awaitable[Platform]]) -> Platform:
    return await start_platform()
