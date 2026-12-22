"""Connections to PostgreSQL and Redis, and the bounded checks that readiness is built on."""

import asyncio
import logging
from collections.abc import Awaitable, Callable

from redis.asyncio import Redis
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, async_sessionmaker, create_async_engine

from shared.config import ServiceSettings
from shared.contracts import Check, CheckState
from shared.schema import SchemaState, schema_state

log = logging.getLogger(__name__)


class Dependencies:
    def __init__(self, settings: ServiceSettings) -> None:
        self._timeout = settings.dependency_timeout_seconds
        self.engine: AsyncEngine = create_async_engine(
            settings.database_url.get_secret_value(),
            pool_pre_ping=True,
            pool_timeout=self._timeout,
            # The library's own default closes most connections after each use, and opening one
            # takes PostgreSQL longer than the query it is for.
            pool_size=settings.database_connections,
            max_overflow=0,
            connect_args={"timeout": self._timeout},
            hide_parameters=True,
        )
        self.sessions = async_sessionmaker(self.engine, expire_on_commit=False)
        self.redis: Redis = Redis.from_url(
            settings.redis_url.get_secret_value(),
            decode_responses=True,
            socket_connect_timeout=self._timeout,
            socket_timeout=self._timeout,
        )

    async def close(self) -> None:
        await self.redis.aclose()
        await self.engine.dispose()

    async def check(self) -> list[Check]:
        return list(
            await asyncio.gather(
                self._bounded("postgres", self._check_postgres),
                self._bounded("redis", self._check_redis),
            )
        )

    async def _bounded(self, name: str, probe: Callable[[], Awaitable[Check]]) -> Check:
        try:
            async with asyncio.timeout(self._timeout):
                return await probe()
        except Exception:
            # Broad on purpose: any failure means "not usable". Detail stays generic because
            # the aggregate is public and driver messages can expose hosts and user names.
            log.warning("dependency_check_failed name=%s", name, exc_info=True)
            return Check(name=name, state=CheckState.FAILED, detail="Not reachable")

    async def _check_postgres(self) -> Check:
        async with self.engine.connect() as conn:
            exists = await conn.scalar(text("SELECT to_regclass('alembic_version') IS NOT NULL"))
            revision = (
                await conn.scalar(text("SELECT version_num FROM alembic_version"))
                if exists
                else None
            )
        if schema_state(revision) is SchemaState.BEHIND:
            return Check(name="postgres", state=CheckState.FAILED, detail="Migrations not applied")
        return Check(name="postgres", state=CheckState.OK, detail="Reachable, schema up to date")

    async def _check_redis(self) -> Check:
        await self.redis.ping()
        return Check(name="redis", state=CheckState.OK, detail="Reachable")
