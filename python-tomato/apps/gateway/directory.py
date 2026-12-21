"""Resolves an API key to its team and settings, reading PostgreSQL directly.

Results are cached in memory, and a PostgreSQL notification removes a team's entries the moment
a change commits. The cache is used only while the notification connection is known to be up;
without it every lookup goes to the database. The short lifetime is a backstop for a connection
that died silently, so a revoked key can never outlive it.
"""

import asyncio
import contextlib
import logging
import time
import uuid
from collections import OrderedDict
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

import asyncpg
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine

from shared.keys import hash_key, looks_like_key
from shared.models import ApiKey, Team
from shared.teams import CONFIG_CHANNEL, TeamConfig, TeamKind

log = logging.getLogger(__name__)
LISTENER_CHECK_SECONDS = 5
RECONNECT_SECONDS = 1


@dataclass(frozen=True)
class TeamContext:
    team_id: uuid.UUID
    team_name: str
    team_kind: TeamKind
    key_id: uuid.UUID
    key_prefix: str
    config_version: int
    config: TeamConfig
    # The earlier of the key's and the team's end. Checked on every use, cached or not.
    valid_until: datetime | None

    def is_valid(self) -> bool:
        return self.valid_until is None or datetime.now(UTC) < self.valid_until


class TeamDirectory:
    def __init__(
        self, engine: AsyncEngine, *, ttl_seconds: float, max_entries: int, timeout_seconds: float
    ) -> None:
        self._engine = engine
        self._ttl = ttl_seconds
        self._max_entries = max_entries
        self._timeout = timeout_seconds
        self._cache: OrderedDict[bytes, tuple[float, TeamContext]] = OrderedDict()
        self._generation = 0
        self.listening = False

    async def resolve(self, secret: str) -> TeamContext | None:
        if not looks_like_key(secret):
            return None
        digest = hash_key(secret)
        context = self._cached(digest)
        if context is None:
            generation = self._generation
            async with asyncio.timeout(self._timeout):
                context = await self._load(digest)
            # Unknown keys are not cached, so a new key works at once. If anything changed while
            # we were reading, the row may already be old: use it now but do not keep it.
            if context and self.listening and generation == self._generation:
                self._cache[digest] = (time.monotonic() + self._ttl, context)
                if len(self._cache) > self._max_entries:
                    self._cache.popitem(last=False)
        return context if context and context.is_valid() else None

    def _cached(self, digest: bytes) -> TeamContext | None:
        entry = self._cache.get(digest)
        if entry is None:
            return None
        if entry[0] <= time.monotonic():
            del self._cache[digest]
            return None
        self._cache.move_to_end(digest)
        return entry[1]

    async def _load(self, digest: bytes) -> TeamContext | None:
        query = (
            select(Team.__table__, ApiKey.id.label("key_id"), ApiKey.prefix, ApiKey.revoked_at)
            .join(ApiKey, ApiKey.team_id == Team.id)
            .where(ApiKey.key_hash == digest, Team.active)
        )
        async with self._engine.connect() as connection:
            row = (await connection.execute(query)).one_or_none()
        if row is None:
            return None
        ends = [moment for moment in (row.revoked_at, row.expires_at) if moment is not None]
        return TeamContext(
            team_id=row.id,
            team_name=row.name,
            team_kind=TeamKind(row.kind),
            key_id=row.key_id,
            key_prefix=row.prefix,
            config_version=row.config_version,
            config=TeamConfig.model_validate(row),
            valid_until=min(ends, default=None),
        )

    def _forget(self, team_id: str | None = None) -> None:
        self._generation += 1
        if team_id is None:
            self._cache.clear()
            return
        for digest in [d for d, (_, c) in self._cache.items() if str(c.team_id) == team_id]:
            del self._cache[digest]

    async def listen(self) -> None:
        """Runs for the life of the process, reconnecting whenever the connection drops."""
        while True:
            try:
                await self._listen_once()
            except Exception:
                log.warning("config_listener_failed", exc_info=True)
            finally:
                self.listening = False
                self._forget()
            await asyncio.sleep(RECONNECT_SECONDS)

    async def _listen_once(self) -> None:
        url = self._engine.url.set(drivername="postgresql").render_as_string(hide_password=False)
        connection: Any = await asyncpg.connect(url, timeout=self._timeout)
        closed = asyncio.Event()
        try:
            connection.add_termination_listener(lambda _: closed.set())
            await connection.add_listener(
                CONFIG_CHANNEL, lambda _c, _p, _ch, team: self._forget(team)
            )
            self._forget()  # changes made while disconnected were never announced to us
            self.listening = True
            log.info("config_listener_connected")
            while not closed.is_set():
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(closed.wait(), LISTENER_CHECK_SECONDS)
                    raise ConnectionError("listener connection closed")
                await connection.execute("SELECT 1", timeout=self._timeout)
        finally:
            self.listening = False
            connection.terminate()
