"""Resolves an API key to its team and settings, and prompts, reading PostgreSQL directly.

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

from shared.experiments import Split
from shared.keys import hash_key, looks_like_key
from shared.models import ApiKey, Experiment, Prompt, PromptVersion, Team
from shared.prompts import PromptContent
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
    owner_team_id: uuid.UUID | None = None

    @property
    def prompt_team_id(self) -> uuid.UUID:
        """An eval's own temporary team uses the prompts of the team it was made for."""
        return self.owner_team_id or self.team_id

    def is_valid(self) -> bool:
        return self.valid_until is None or datetime.now(UTC) < self.valid_until


@dataclass(frozen=True)
class FoundPrompt:
    number: int
    content: PromptContent


@dataclass(frozen=True)
class RunningExperiment:
    id: uuid.UUID
    name: str
    salt: bytes
    split: Split


PromptKey = tuple[uuid.UUID, str, int | None]
ExperimentKey = tuple[uuid.UUID, str]


class TeamDirectory:
    def __init__(
        self, engine: AsyncEngine, *, ttl_seconds: float, max_entries: int, timeout_seconds: float
    ) -> None:
        self._engine = engine
        self._ttl = ttl_seconds
        self._max_entries = max_entries
        self._timeout = timeout_seconds
        self._cache: OrderedDict[bytes, tuple[float, TeamContext]] = OrderedDict()
        self._prompts: OrderedDict[PromptKey, tuple[float, FoundPrompt]] = OrderedDict()
        # None is kept too: most prompts have no experiment, and a start is announced like a change.
        self._experiments: OrderedDict[ExperimentKey, tuple[float, RunningExperiment | None]] = (
            OrderedDict()
        )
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
            owner_team_id=row.owner_team_id,
        )

    async def prompt(
        self, team_id: uuid.UUID, name: str, version: int | None
    ) -> FoundPrompt | None:
        """The version asked for, or the active one. Promotions clear this like other settings."""
        key = (team_id, name, version)
        entry = self._prompts.get(key)
        if entry and entry[0] > time.monotonic():
            self._prompts.move_to_end(key)
            return entry[1]
        self._prompts.pop(key, None)
        generation = self._generation
        query = (
            select(PromptVersion.number, PromptVersion.messages, PromptVersion.variables)
            .join(Prompt, Prompt.id == PromptVersion.prompt_id)
            .where(Prompt.team_id == team_id, Prompt.name == name)
            .where(PromptVersion.number == (Prompt.active_version if version is None else version))
        )
        async with asyncio.timeout(self._timeout), self._engine.connect() as connection:
            row = (await connection.execute(query)).one_or_none()
        if row is None:
            return None
        content = PromptContent.model_validate(
            {"messages": row.messages, "variables": row.variables}
        )
        found = FoundPrompt(row.number, content)
        if self.listening and generation == self._generation:
            self._prompts[key] = (time.monotonic() + self._ttl, found)
            if len(self._prompts) > self._max_entries:
                self._prompts.popitem(last=False)
        return found

    async def experiment(self, team_id: uuid.UUID, name: str) -> RunningExperiment | None:
        """The experiment running on this team's prompt, if any."""
        key = (team_id, name)
        entry = self._experiments.get(key)
        if entry and entry[0] > time.monotonic():
            self._experiments.move_to_end(key)
            return entry[1]
        self._experiments.pop(key, None)
        generation = self._generation
        query = (
            select(Experiment.id, Experiment.name, Experiment.salt, Experiment.variants)
            .join(Prompt, Prompt.id == Experiment.prompt_id)
            .where(Prompt.team_id == team_id, Prompt.name == name)
            .where(Experiment.status == "running")
        )
        async with asyncio.timeout(self._timeout), self._engine.connect() as connection:
            row = (await connection.execute(query)).one_or_none()
        found = (
            RunningExperiment(
                row.id, row.name, bytes(row.salt), Split.model_validate({"variants": row.variants})
            )
            if row
            else None
        )
        if self.listening and generation == self._generation:
            self._experiments[key] = (time.monotonic() + self._ttl, found)
            if len(self._experiments) > self._max_entries:
                self._experiments.popitem(last=False)
        return found

    def _forget(self, team_id: str | None = None) -> None:
        self._generation += 1
        if team_id is None:
            self._cache.clear()
            self._prompts.clear()
            self._experiments.clear()
            return
        for named in [k for k in self._experiments if str(k[0]) == team_id]:
            del self._experiments[named]
        for digest in [d for d, (_, c) in self._cache.items() if str(c.team_id) == team_id]:
            del self._cache[digest]
        for key in [k for k in self._prompts if str(k[0]) == team_id]:
            del self._prompts[key]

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
