"""Moves traces from the Redis Stream into PostgreSQL, storing each request once.

Delivery is at least once. An entry is acknowledged, and removed from the stream, only after its
row has been committed. A worker that dies in between leaves the entry to another worker, and the
unique request id turns the second insert into nothing. What can never be stored goes to a
quarantine stream, so one bad entry cannot hold up the rest.
"""

import asyncio
import logging
import time
from datetime import UTC, datetime, timedelta
from typing import Any

import asyncpg
from pydantic import ValidationError
from redis.asyncio import Redis
from redis.exceptions import RedisError, ResponseError
from sqlalchemy import delete, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.exc import DBAPIError, SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncEngine

from shared.config import TraceWorkerSettings
from shared.models import RequestTrace
from shared.redaction import redact_text
from shared.traces import FIELD, GROUP, Reporter, TraceEvent

log = logging.getLogger(__name__)
BLOCK_SECONDS = 1.0
MAX_PAUSE_SECONDS = 5.0
QUARANTINE_LENGTH = 1000
QUARANTINE_CHARS = 16_000
PURGE_SECONDS = 3600
PURGE_BATCH = 5000
FORGET_CONSUMER_MS = 60 * 60 * 1000

Entry = tuple[str, dict[str, str] | None]


def _is_the_data_at_fault(error: DBAPIError) -> bool:
    """Whether PostgreSQL or its driver refused a value, as opposed to being unavailable."""
    # Class 22 is a value it cannot store, and class 23 is a broken constraint.
    state = str(getattr(error.orig, "sqlstate", None) or "")
    cause = error.orig.__cause__ if error.orig else None
    return state[:2] in {"22", "23"} or isinstance(cause, asyncpg.DataError)


class Consumer:
    def __init__(self, redis: Redis, engine: AsyncEngine, settings: TraceWorkerSettings) -> None:
        self._redis = redis
        self._engine = engine
        self._stream = settings.trace_stream
        self._batch_size = settings.trace_batch_size
        self._claim_idle_ms = int(settings.trace_claim_idle_seconds * 1000)
        self._max_deliveries = settings.trace_max_deliveries
        self._timeout = settings.dependency_timeout_seconds
        self._retention = timedelta(days=settings.trace_retention_days)
        self._interval = settings.heartbeat_interval_seconds
        # Redis must answer an empty read before the connection's own timeout ends it.
        self._block_ms = max(1, int(min(BLOCK_SECONDS, self._timeout / 2) * 1000))
        self._next_claim = 0.0
        self._database = "ok"
        self._last_stored_at: str | None = None
        self.reporter = Reporter(self._stream, "worker", self.state)
        self.name = self.reporter.instance

    def state(self) -> dict[str, Any]:
        return {"database": self._database, "last_stored_at": self._last_stored_at}

    async def run_forever(self) -> None:
        pause = 0.0
        while True:
            try:
                await self.run_once()
                pause = 0.0
                continue
            except ResponseError as error:
                # Redis was emptied, or this is the first start.
                if "NOGROUP" in str(error) and await self._create_group():
                    continue
                log.warning("trace_stream_failed", exc_info=True)
            except (RedisError, OSError):
                log.warning("trace_stream_unavailable", exc_info=True)
            except Exception:
                log.error("trace_worker_failed", exc_info=True)
            pause = min(MAX_PAUSE_SECONDS, pause * 2 or 0.25)
            await asyncio.sleep(pause)

    async def _create_group(self) -> bool:
        try:
            # From the start, so that traces sent before the first worker existed are stored too.
            await self._redis.xgroup_create(self._stream, GROUP, id="0", mkstream=True)
        except (RedisError, OSError) as error:
            return "BUSYGROUP" in str(error)
        return True

    async def run_once(self) -> int:
        """One batch, abandoned entries first. Returns how many entries it dealt with."""
        entries: list[Entry] = []
        if time.monotonic() >= self._next_claim:
            entries = await self._claim_abandoned()
            if not entries:
                self._next_claim = time.monotonic() + min(5.0, self._claim_idle_ms / 1000)
        if not entries:
            found: Any = await self._redis.xreadgroup(
                GROUP,
                self.name,
                {self._stream: ">"},
                count=self._batch_size,
                block=self._block_ms,
            )
            entries = found[0][1] if found else []
        if entries:
            await self._store(entries)
        return len(entries)

    async def _claim_abandoned(self) -> list[Entry]:
        _, entries, _ = await self._redis.xautoclaim(
            self._stream, GROUP, self.name, self._claim_idle_ms, count=self._batch_size
        )
        if not entries:
            return []
        self.reporter.add(reclaimed=len(entries))
        log.info("traces_reclaimed count=%s", len(entries))
        mine: Any = await self._redis.xpending_range(
            self._stream, GROUP, "-", "+", self._batch_size, consumername=self.name
        )
        # One that is claimed again and again probably stops the workers that try to store it.
        tired = {p["message_id"] for p in mine if p["times_delivered"] > self._max_deliveries}
        await self._quarantine([e for e in entries if e[0] in tired], "too_many_deliveries")
        return [entry for entry in entries if entry[0] not in tired]

    async def _store(self, entries: list[Entry]) -> None:
        good: dict[str, TraceEvent] = {}
        unreadable: list[Entry] = []
        for entry in entries:
            try:
                good[entry[0]] = TraceEvent.model_validate_json((entry[1] or {})[FIELD])
            except (ValidationError, KeyError):
                unreadable.append(entry)
        await self._quarantine(unreadable, "unreadable")
        refused = await self._insert_patiently(good)
        await self._quarantine([e for e in entries if e[0] in refused], "refused_by_database")
        await self._finish([entry_id for entry_id in good if entry_id not in refused])

    async def _insert_patiently(self, events: dict[str, TraceEvent]) -> set[str]:
        """Waits for as long as the database is down. That is never the fault of an entry."""
        pause = 0.0
        while events:
            try:
                return await self._insert(events)
            except (SQLAlchemyError, OSError):  # TimeoutError is an OSError
                self._database = "unavailable"
                self.reporter.add(insert_retries=1)
                log.warning("trace_insert_failed count=%s", len(events), exc_info=True)
                pause = min(MAX_PAUSE_SECONDS, pause * 2 or 0.25)
                await asyncio.sleep(pause)
        return set()

    async def _insert(self, events: dict[str, TraceEvent]) -> set[str]:
        """Returns the entries that the database will never accept."""
        refused: set[str] = set()
        try:
            stored = await self._insert_rows(list(events.values()))
        except DBAPIError as error:
            if not _is_the_data_at_fault(error):
                raise
            stored = 0  # at least one of them is bad, so find out which
            for entry_id, event in events.items():
                try:
                    stored += await self._insert_rows([event])
                except DBAPIError as one:
                    if not _is_the_data_at_fault(one):
                        raise
                    refused.add(entry_id)
        self._database = "ok"
        self._last_stored_at = datetime.now(UTC).isoformat()
        duplicates = len(events) - len(refused) - stored
        self.reporter.add(stored=stored, duplicates=duplicates)
        return refused

    async def _insert_rows(self, events: list[TraceEvent]) -> int:
        rows = [
            event.model_dump(exclude={"attempts"})
            | {"attempts": event.model_dump(mode="json")["attempts"]}
            for event in events
        ]
        query = (
            insert(RequestTrace)
            .values(rows)
            .on_conflict_do_nothing(index_elements=[RequestTrace.request_id])
            .returning(RequestTrace.id)
        )
        async with asyncio.timeout(self._timeout), self._engine.begin() as db:
            return len((await db.execute(query)).all())

    async def _finish(self, entry_ids: list[str]) -> None:
        if not entry_ids:
            return
        async with self._redis.pipeline(transaction=True) as pipe:
            pipe.xack(self._stream, GROUP, *entry_ids)
            pipe.xdel(self._stream, *entry_ids)  # so the stream holds only unfinished work
            await pipe.execute()

    async def _quarantine(self, entries: list[Entry], reason: str) -> None:
        if not entries:
            return
        log.error("traces_quarantined count=%s reason=%s", len(entries), reason)
        async with self._redis.pipeline(transaction=True) as pipe:
            for entry_id, fields in entries:
                # Only gateways should write here, but whatever this is, it did not look like it.
                body = redact_text(str((fields or {}).get(FIELD, fields))[:QUARANTINE_CHARS])
                pipe.xadd(
                    f"{self._stream}:quarantine",
                    {"entry": entry_id, "reason": reason, FIELD: body},
                    maxlen=QUARANTINE_LENGTH,
                )
                pipe.xack(self._stream, GROUP, entry_id)
                pipe.xdel(self._stream, entry_id)
            await pipe.execute()
        self.reporter.add(quarantined=len(entries))

    async def tidy_forever(self) -> None:
        while True:
            try:
                await self.purge()
                await self._forget_consumers()
            except (SQLAlchemyError, RedisError, OSError):
                log.warning("trace_tidy_failed", exc_info=True)
            await asyncio.sleep(PURGE_SECONDS)

    async def purge(self) -> int:
        """Deletes traces older than the retention period, a few at a time."""
        before, removed = datetime.now(UTC) - self._retention, 0
        while True:
            old = (
                select(RequestTrace.id)
                .where(RequestTrace.started_at < before)
                .order_by(RequestTrace.started_at, RequestTrace.id)
                .limit(PURGE_BATCH)
            )
            async with self._engine.begin() as db:
                gone = await db.execute(
                    delete(RequestTrace).where(RequestTrace.id.in_(old)).returning(RequestTrace.id)
                )
                count = len(gone.all())
            removed += count
            if count < PURGE_BATCH:
                break
        if removed:
            log.info("traces_expired count=%s", removed)
        return removed

    async def _forget_consumers(self) -> None:
        """Every start uses a new name. Old names go once they hold nothing."""
        if not await self._redis.exists(self._stream):
            return
        groups = await self._redis.xinfo_groups(self._stream)
        if all(group["name"] != GROUP for group in groups):
            return
        for consumer in await self._redis.xinfo_consumers(self._stream, GROUP):
            if consumer["pending"] == 0 and consumer["idle"] > FORGET_CONSUMER_MS:
                await self._redis.xgroup_delconsumer(self._stream, GROUP, consumer["name"])
