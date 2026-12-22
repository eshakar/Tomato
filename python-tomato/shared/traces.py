"""What is recorded about each chat request, and how it travels from the gateways to the worker.

A trace holds decisions, counts and times. It never holds messages, model output, unknown model
names, other header values or keys. The path is: gateway buffer, Redis Stream, worker, PostgreSQL.
Nothing on it may delay a response, and billing never depends on it: the ledger does its own work.
"""

import asyncio
import json
import logging
import time
import uuid
from collections import Counter
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from enum import StrEnum
from typing import Annotated, Any

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field
from redis.asyncio import Redis
from redis.exceptions import RedisError

log = logging.getLogger(__name__)
GROUP = "trace-writers"
FIELD = "event"  # the only field of a stream entry
MISSED_REPORTS = 3
FORGET_AFTER = timedelta(hours=1)

Name = Annotated[str, Field(max_length=200)]
Label = Annotated[str, Field(max_length=32)]
Count = Annotated[int, Field(ge=0, le=2**62)]
Milliseconds = Annotated[int, Field(ge=0, le=2**31 - 1)]


class Outcome(StrEnum):
    OK = "ok"
    REFUSED = "refused"  # a 4xx: the key, a limit or the request itself was the reason
    FAILED = "failed"  # a 5xx, or a stream that broke after it had started
    CANCELLED = "cancelled"  # the client left first


class Billing(StrEnum):
    """What had happened to the money when the request ended. The ledger has the final word."""

    NONE = "none"
    RESERVED = "reserved"
    PENDING = "pending"
    SETTLED = "settled"
    RELEASED = "released"


class Repair(StrEnum):
    NONE = "none"
    SUCCEEDED = "succeeded"
    FAILED = "failed"


class Recorded(BaseModel):
    # Unknown fields are ignored, so an older worker can read what a newer gateway sends.
    model_config = ConfigDict(frozen=True, extra="ignore")


class AttemptTrace(Recorded):
    provider: Label
    model: Name
    outcome: Label
    status: int | None = None
    duration_ms: Milliseconds | None = None
    input_tokens: Count | None = None
    output_tokens: Count | None = None
    cost_inr: Decimal | None = None
    billing: Billing = Billing.NONE


class TraceEvent(Recorded):
    request_id: Annotated[str, Field(pattern=r"^req_[0-9a-f]{32}$")]
    started_at: AwareDatetime
    provider_mode: Label
    # Empty when the key was missing or not valid. What the caller sent instead is not kept.
    team_id: uuid.UUID | None = None
    key_id: uuid.UUID | None = None
    key_prefix: Label | None = None

    status: Annotated[int, Field(ge=100, le=599)]
    outcome: Outcome
    error_code: Annotated[str, Field(max_length=64)] | None = None
    streamed: bool | None = None  # unknown if the request was refused before it was read
    first_token_ms: Milliseconds | None = None  # streams only
    total_ms: Milliseconds

    requested_model: Name | None = None
    strategy: Label | None = None
    chaos: Label | None = None
    provider: Label | None = None  # of the answer, also when it came from the cache
    model: Name | None = None
    prompt_version: Name | None = None  # name@version, if one was used
    fallback: bool = False
    repair: Repair = Repair.NONE

    input_tokens: Count = 0
    output_tokens: Count = 0
    cost_inr: Decimal = Decimal(0)
    billing: Billing = Billing.NONE

    cache_result: Label | None = None
    cache_reason: Label | None = None
    cache_similarity: float | None = None
    # False if this gateway counted the key's requests alone, because Redis did not answer.
    shared_rate_limit: bool | None = None
    redactions: dict[Label, Count] = Field(default_factory=dict)

    agent_run_id: uuid.UUID | None = None
    agent_step: Annotated[int, Field(ge=0, le=999)] | None = None

    # A/B experiments. The unit is a salted pseudonym of the team or session, never the session.
    experiment_id: uuid.UUID | None = None
    variant: Annotated[str, Field(max_length=32)] | None = None
    experiment_unit: Annotated[str, Field(pattern=r"^[0-9a-f]{16}$")] | None = None
    # How the answer ended, as the provider said: stop, length, tool_calls, content_filter.
    finish_reason: Label | None = None
    model_refusal: bool = False  # the model answered with a refusal instead of content

    # Which models were looked at, and why each was ranked or skipped.
    decision: dict[str, Any] = Field(default_factory=dict)
    attempts: list[AttemptTrace] = Field(default_factory=list, max_length=100)


class Reporter:
    """Publishes one process's counters and current state, for GET /api/admin/traces/health.

    Counters that could not be sent are kept and sent later, so an outage does not hide drops.
    """

    def __init__(self, stream: str, role: str, state: Callable[[], dict[str, Any]]) -> None:
        self.instance = f"{role}-{uuid.uuid4().hex[:8]}"
        self._stream = stream
        self._role = role
        self._state = state
        self._unsent: Counter[str] = Counter()

    def add(self, **counts: int) -> None:
        self._unsent.update(counts)

    async def send(self, redis: Redis, interval: float) -> None:
        counts, self._unsent = self._unsent, Counter()
        report = self._state() | {
            "role": self._role,
            "seen_at": datetime.now(UTC).isoformat(),
            "expires_in": interval * MISSED_REPORTS,
        }
        try:
            async with redis.pipeline(transaction=True) as pipe:
                for name, count in counts.items():
                    if count:
                        pipe.hincrby(f"{self._stream}:totals", name, count)
                pipe.hset(f"{self._stream}:instances", self.instance, json.dumps(report))
                await pipe.execute()
        except BaseException:
            self._unsent.update(counts)
            raise

    async def run_forever(self, redis: Redis, interval: float) -> None:
        while True:
            try:
                await self.send(redis, interval)
            except (RedisError, OSError):
                log.warning("trace_report_failed", exc_info=True)
            await asyncio.sleep(interval)

    async def leave(self, redis: Redis, interval: float) -> None:
        """On a normal stop: the last counters, then no more mention of this process."""
        await self.send(redis, interval)
        await redis.hdel(f"{self._stream}:instances", self.instance)


class PipelineState(BaseModel):
    """Numbers from Redis. `waiting` and `in_progress` together are what is not stored yet."""

    waiting: int
    in_progress: int
    oldest_seconds: float | None
    quarantined: int
    totals: dict[str, int]
    instances: list[dict[str, Any]]


async def read_pipeline(redis: Redis, stream: str) -> PipelineState:
    """Raises RedisError or OSError if the stream itself cannot be read."""
    now = datetime.now(UTC)
    length = int(await redis.xlen(stream))
    # The worker deletes what it has stored, so the first entry is the oldest unfinished one.
    first: Any = await redis.xrange(stream, count=1)
    groups = await redis.xinfo_groups(stream) if length else []
    in_progress = sum(int(g["pending"]) for g in groups if g["name"] == GROUP)
    raw = await redis.hgetall(f"{stream}:instances")
    instances, forgotten = [], []
    for name, text in raw.items():
        report = json.loads(text)
        age = now - datetime.fromisoformat(report["seen_at"])
        if age > FORGET_AFTER:
            forgotten.append(name)
        elif age.total_seconds() <= report.pop("expires_in"):
            instances.append({"instance": name} | report)
    if forgotten:
        await redis.hdel(f"{stream}:instances", *forgotten)
    totals = await redis.hgetall(f"{stream}:totals")
    return PipelineState(
        waiting=max(0, length - in_progress),
        in_progress=in_progress,
        oldest_seconds=(
            max(0.0, time.time() - int(first[0][0].split("-")[0]) / 1000) if first else None
        ),
        quarantined=int(await redis.xlen(f"{stream}:quarantine")),
        totals={name: int(count) for name, count in sorted(totals.items())},
        instances=sorted(instances, key=lambda item: str(item["instance"])),
    )
