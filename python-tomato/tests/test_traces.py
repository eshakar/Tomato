"""What the gateway records, how the worker stores it, and what happens in an outage."""

import asyncio
import contextlib
import json
import time
import uuid
from collections.abc import AsyncIterator, Callable, Iterator
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

import httpx
import pytest
import redis as sync_redis
from redis.asyncio import Redis
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

from apps.gateway.traces import UNKNOWN_CALLERS_PER_SECOND, TracePublisher
from apps.trace_worker.app import create_app as create_worker
from apps.trace_worker.consumer import Consumer
from shared.config import GatewaySettings, TraceWorkerSettings
from shared.models import RequestTrace
from shared.traces import FIELD, GROUP, TraceEvent, read_pipeline
from tests.conftest import STOP, USAGE, Gateway, Upstream, answer, delta, serve

pytestmark = pytest.mark.integration
Start = Callable[..., Gateway]
DEAD_REDIS = "redis://127.0.0.1:1/0"


class Stream:
    """The Redis side, seen from a test that runs outside the gateway's event loop."""

    def __init__(self, url: str, name: str) -> None:
        self.name = name
        self.redis: Any = sync_redis.Redis.from_url(url, decode_responses=True)

    def raw(self, count: int) -> list[str]:
        deadline = time.monotonic() + 8
        while True:
            with contextlib.suppress(sync_redis.RedisError):
                entries = self.redis.xrange(self.name)
                if len(entries) >= count or time.monotonic() > deadline:
                    assert len(entries) == count
                    return [fields[FIELD] for _, fields in entries]
            assert time.monotonic() < deadline
            time.sleep(0.02)

    def events(self, count: int) -> list[TraceEvent]:
        return [TraceEvent.model_validate_json(raw) for raw in self.raw(count)]


@pytest.fixture
def name(monkeypatch: pytest.MonkeyPatch) -> str:
    stream = f"test:{uuid.uuid4().hex}"
    monkeypatch.setenv("TOMATO_TRACE_STREAM", stream)
    monkeypatch.setenv("TOMATO_HEARTBEAT_INTERVAL_SECONDS", "0.1")
    return stream


@pytest.fixture
def stream(name: str, redis_url: str) -> Iterator[Stream]:
    found = Stream(redis_url, name)
    yield found
    found.redis.close()


def eventually(condition: Callable[[], bool], limit: float = 8) -> None:
    deadline = time.monotonic() + limit
    while not condition():
        assert time.monotonic() < deadline, "condition was not met in time"
        time.sleep(0.02)


# What the gateway records


def test_a_complete_answer(stream: Stream, gateway: Gateway, upstream: Upstream) -> None:
    upstream.reply = answer()
    [key] = gateway.team()
    run = uuid.uuid4()
    agent = {"X-Tomato-Agent-Run": str(run), "X-Tomato-Agent-Step": "3"}
    reply = gateway.post(key, headers=agent)
    assert reply.status_code == 200
    [event] = stream.events(1)
    assert event.request_id == reply.headers["x-request-id"]
    assert (event.status, event.outcome, event.error_code) == (200, "ok", None)
    assert event.key_prefix and key.startswith(event.key_prefix) and event.key_prefix != key
    assert event.team_id and event.key_id
    assert (event.provider, event.model, event.strategy) == (
        "groq",
        "openai/gpt-oss-20b",
        "cheapest",
    )
    assert (event.agent_run_id, event.agent_step) == (run, 3)
    assert (event.input_tokens, event.output_tokens, event.billing) == (1000, 50, "settled")
    settled = gateway.entries("reserved", "settled")[-1]
    assert event.cost_inr == settled.spend_inr > 0, "the trace agrees with the ledger"
    assert event.attempts[0].cost_inr == event.cost_inr
    assert (event.streamed, event.first_token_ms, event.shared_rate_limit) == (False, None, True)
    assert (event.fallback, event.repair, event.prompt_version) == (False, "none", None)
    assert reply.headers["x-tomato-cache"].startswith(event.cache_result or "missing")
    ranked = [note.get("rank") for note in event.decision["considered"]]
    assert 1 in ranked


def test_a_stream_is_recorded_when_it_ends(
    stream: Stream, gateway: Gateway, upstream: Upstream
) -> None:
    upstream.stream(delta("a"), STOP, {"choices": [], "usage": USAGE}, "data: [DONE]\n\n")
    gateway.post(*gateway.team(), stream=True)
    [event] = stream.events(1)
    assert (event.outcome, event.streamed, event.billing) == ("ok", True, "settled")
    assert event.first_token_ms is not None and event.first_token_ms <= event.total_ms
    assert event.output_tokens == 50 and event.cost_inr > 0, "known only at the end"


def test_refusals_are_recorded(stream: Stream, gateway: Gateway, upstream: Upstream) -> None:
    [key] = gateway.team(rpm=1, blocked_topics=["gambling"])
    [poor] = gateway.team(monthly_budget_inr=0)
    canary = "canary-secret-key"
    asked = [{"role": "user", "content": "How do I place a bet on the final?"}]
    statuses = [
        gateway.post(canary).status_code,
        gateway.post(key, messages=asked).status_code,
        gateway.post(key).status_code,
        gateway.post(poor, made_up=1).status_code,
        gateway.post(poor).status_code,
    ]
    assert statuses == [401, 400, 429, 400, 429]
    events = stream.events(5)
    assert [e.error_code for e in events] == [
        "invalid_api_key",
        "blocked_topic",
        "rate_limit_exceeded",
        "invalid_value",
        "budget_exceeded",
    ]
    assert {e.outcome for e in events} == {"refused"}
    assert [e.team_id is None for e in events] == [True, False, False, False, False]
    assert events[0].key_prefix is None and canary not in " ".join(stream.raw(5))
    assert events[-1].billing == "none" and events[-1].decision["over_limit"]


def test_nothing_personal_or_written_by_the_caller_is_recorded(
    stream: Stream, gateway: Gateway, upstream: Upstream
) -> None:
    upstream.reply = answer("canary-output raj@example.com")
    [key] = gateway.team()
    gateway.post(
        key,
        model="canary-model",
        messages=[{"role": "user", "content": "canary-prompt raj@example.com"}],
        user="canary-user",
        headers={"X-Tomato-Agent-Run": "canary-run", "X-Tomato-Agent-Step": "raj@example.com"},
    )
    [raw] = stream.raw(1)
    assert "canary" not in raw and "raj" not in raw and key not in raw
    event = TraceEvent.model_validate_json(raw)
    assert (event.requested_model, event.redactions) == ("unknown", {"email": 1})
    assert event.agent_run_id is None and event.agent_step is None


def test_a_failure_and_a_fallback(stream: Stream, start: Start, upstream: Upstream) -> None:
    gateway = start(TOMATO_EVAL_ENABLED="true", TOMATO_RETRY_BASE_SECONDS="0.01")
    [key] = gateway.team()
    assert gateway.post(key).status_code == 503  # the scripted provider answers 500
    upstream.reply = answer()
    reply = gateway.post(key, headers={"X-Tomato-Chaos": "fail-provider=groq"})
    assert reply.headers["x-tomato-provider"] == "gemini"
    failed, rescued = stream.events(2)
    assert (failed.status, failed.outcome) == (503, "failed")
    assert failed.error_code == "all_providers_unavailable" and failed.model is None
    assert {(a.outcome, a.status, a.billing) for a in failed.attempts} == {
        ("unavailable", 500, "released")
    }
    assert (rescued.outcome, rescued.fallback, rescued.chaos) == ("ok", True, "groq")
    assert [(a.provider, a.outcome) for a in rescued.attempts] == [
        ("groq", "chaos"),
        ("gemini", "ok"),
    ]


def test_a_stream_that_breaks_is_a_failure_with_status_200(
    stream: Stream, gateway: Gateway, upstream: Upstream
) -> None:
    upstream.stream(delta("half"))
    assert gateway.post(*gateway.team(), stream=True).status_code == 200
    [event] = stream.events(1)
    assert (event.status, event.outcome) == (200, "failed")
    assert event.error_code == "provider_unavailable"
    assert event.attempts[-1].outcome != "ok" and event.billing == "pending"


@pytest.mark.parametrize("after_output", [False, True])
def test_a_client_that_leaves(
    stream: Stream, gateway: Gateway, upstream: Upstream, after_output: bool
) -> None:
    [key] = gateway.team()
    if after_output:
        upstream.stream(delta("one"), then_hang=True)
    extra = {} if after_output else {"stop": "hang"}
    body = {"messages": [{"role": "user", "content": "x"}], "stream": after_output} | extra
    headers = {"Authorization": f"Bearer {key}"}
    url = f"{gateway.url}/v1/chat/completions"
    with (
        contextlib.suppress(httpx.ReadTimeout),
        httpx.stream("POST", url, json=body, headers=headers, timeout=1, trust_env=False) as reply,
    ):
        next(reply.iter_text())
    [event] = stream.events(1)
    assert event.outcome == "cancelled" and event.error_code is None
    assert event.status == (200 if after_output else 499)
    assert event.attempts[-1].outcome == "cancelled"
    assert event.billing == "pending", "nobody knows yet what it used"


def test_cache_hits_and_repairs(stream: Stream, gateway: Gateway, upstream: Upstream) -> None:
    [key] = gateway.team(rpm=1000)  # it asks until the encoder has loaded
    question = [{"role": "user", "content": "What is osmosis?"}]
    upstream.reply = answer("Water moving through a membrane.")

    def result() -> str:
        reply = gateway.post(key, messages=question)
        return str(reply.headers["x-tomato-cache"]).split(";")[0]

    asked = 1
    while result() != "hit":  # the encoder may still be loading
        asked += 1
        assert asked < 200
        time.sleep(0.05)
    hit = stream.events(asked)[-1]
    assert (hit.cache_result, hit.outcome, hit.model) == ("hit", "ok", "openai/gpt-oss-20b")
    assert hit.attempts == [] and hit.cost_inr == 0 and hit.billing == "none"

    schema = {"type": "object", "properties": {"n": {"type": "integer"}}, "required": ["n"]}
    form = {"type": "json_schema", "json_schema": {"name": "r", "schema": schema}}
    texts = ["wrong", '{"n":1}', "wrong", "wrong"]
    upstream.reply = lambda: answer(texts.pop(0))()
    assert gateway.post(key, response_format=form).status_code == 200
    assert gateway.post(key, response_format=form).status_code == 502
    fixed, broken = stream.events(asked + 2)[-2:]
    assert (fixed.repair, fixed.input_tokens, fixed.fallback) == ("succeeded", 2000, False)
    assert (broken.repair, broken.error_code) == ("failed", "invalid_structured_output")
    assert fixed.cost_inr == sum(a.cost_inr or 0 for a in fixed.attempts) > 0


def test_a_crash_keeps_its_request_id(
    stream: Stream, gateway: Gateway, monkeypatch: pytest.MonkeyPatch
) -> None:
    [key] = gateway.team()

    async def broken(*_: Any) -> Any:
        raise RuntimeError("canary")

    monkeypatch.setattr(gateway.app.state.limiter, "take", broken)
    reply = gateway.post(key)
    assert reply.status_code == 500 and "canary" not in reply.text
    [event] = stream.events(1)
    assert event.request_id == reply.headers["x-request-id"]
    assert (event.outcome, event.error_code) == ("failed", "internal_error")


# When traces cannot leave the gateway


def test_a_trace_outage_alone_is_not_a_rate_limit_outage(
    stream: Stream, gateway: Gateway, upstream: Upstream
) -> None:
    upstream.reply = answer()
    [key] = gateway.team(rpm=2)
    stream.redis.set(stream.name, "not a stream")  # every XADD now fails; the rest of Redis works
    replies = [gateway.post(key) for _ in range(3)]
    assert [r.status_code for r in replies] == [200, 200, 429], "limits still shared and exact"
    publisher: TracePublisher = gateway.app.state.traces
    eventually(lambda: publisher.state()["transport"] == "unavailable")
    assert publisher.state()["rate_limit_store"] == "ok"
    gateway.entries("reserved", "settled", "reserved", "settled")  # billing did not need traces

    stream.redis.delete(stream.name)
    events = stream.events(3)
    assert [e.status for e in events] == [200, 200, 429], "nothing was lost, and order was kept"
    assert [e.shared_rate_limit for e in events] == [True] * 3
    eventually(lambda: publisher.state() == publisher.state() | {"transport": "ok", "buffered": 0})


def test_without_redis_answers_and_billing_go_on(
    name: str, start: Start, upstream: Upstream
) -> None:
    upstream.reply = answer()
    gateway = start(TOMATO_REDIS_URL=DEAD_REDIS, TOMATO_HEALTH_TIMEOUT_SECONDS="0.2")
    [key] = gateway.team(rpm=2)
    gateway.post(key)
    started = time.monotonic()
    assert [gateway.post(key).status_code for _ in range(2)] == [200, 429]
    assert time.monotonic() - started < 3
    gateway.entries("reserved", "settled", "reserved", "settled")
    publisher: TracePublisher = gateway.app.state.traces
    eventually(lambda: publisher.state()["transport"] == "unavailable")
    state = publisher.state()
    assert state["rate_limit_store"] == "unavailable"
    assert state["buffered"] == 3, "kept in memory until Redis returns"


def test_a_full_stream_holds_gateways_back_instead_of_losing_the_oldest(
    stream: Stream, start: Start, upstream: Upstream
) -> None:
    upstream.reply = answer()
    gateway = start(TOMATO_TRACE_STREAM_MAX_LENGTH="1", TOMATO_TRACE_BUFFER_SIZE="1")
    [key] = gateway.team()
    first = gateway.post(key).headers["x-request-id"]
    assert stream.events(1)[0].request_id == first
    publisher: TracePublisher = gateway.app.state.traces
    assert gateway.post(key).status_code == 200
    eventually(lambda: publisher.state()["transport"] == "stream_full")
    assert [gateway.post(key).status_code for _ in range(3)] == [200] * 3
    assert publisher.state()["buffered"] == 2, "one being sent and one waiting"
    totals = f"{stream.name}:totals"
    eventually(lambda: stream.redis.hget(totals, "dropped") == "2")
    assert stream.redis.xlen(stream.name) == 1


def make_event(**changes: Any) -> TraceEvent:
    values = {
        "request_id": f"req_{uuid.uuid4().hex}",
        "started_at": datetime.now(UTC),
        "provider_mode": "fixture",
        "team_id": uuid.uuid4(),
        "status": 200,
        "outcome": "ok",
        "total_ms": 10,
        "cost_inr": Decimal("0.0123"),
        "attempts": [{"provider": "groq", "model": "m", "outcome": "ok", "cost_inr": "0.0123"}],
    }
    return TraceEvent.model_validate(values | changes)


@pytest.fixture
def settings(
    name: str, monkeypatch: pytest.MonkeyPatch, migrated_database: str, redis_url: str
) -> TraceWorkerSettings:
    monkeypatch.setenv("TOMATO_DATABASE_URL", migrated_database)
    monkeypatch.setenv("TOMATO_REDIS_URL", redis_url)
    monkeypatch.setenv("TOMATO_PORT", "8000")
    monkeypatch.setenv("TOMATO_DEPENDENCY_TIMEOUT_SECONDS", "8")
    return TraceWorkerSettings()


async def test_a_full_buffer_drops_without_waiting(
    settings: TraceWorkerSettings, monkeypatch: pytest.MonkeyPatch, redis: Redis
) -> None:
    monkeypatch.setenv("TOMATO_TRACE_BUFFER_SIZE", "10")
    publisher = TracePublisher(GatewaySettings())  # nothing is taking traces out of it
    started = time.perf_counter()
    for _ in range(1000):
        publisher.offer(make_event())
    assert time.perf_counter() - started < 1
    assert publisher.state()["buffered"] == 10
    await publisher.drain(redis)  # and a normal stop still delivers what was kept
    pipeline = await read_pipeline(redis, settings.trace_stream)
    assert pipeline.totals == {"dropped": 990, "published": 10}
    assert pipeline.waiting == 10 and pipeline.instances == []


def test_requests_without_a_key_cannot_crowd_out_the_others(
    settings: TraceWorkerSettings, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("apps.gateway.traces.time.monotonic", lambda: 1000.0)
    publisher = TracePublisher(GatewaySettings())
    for _ in range(100):
        publisher.offer(make_event(team_id=None, status=401, outcome="refused"))
    publisher.offer(make_event())
    assert publisher.state()["buffered"] == UNKNOWN_CALLERS_PER_SECOND + 1


# The worker


@pytest.fixture
async def redis(redis_url: str) -> AsyncIterator[Redis]:
    client: Redis = Redis.from_url(redis_url, decode_responses=True)
    yield client
    await client.aclose()


@pytest.fixture
async def engine(migrated_database: str) -> AsyncIterator[AsyncEngine]:
    found = create_async_engine(migrated_database)
    yield found
    await found.dispose()


@pytest.fixture
async def worker(settings: TraceWorkerSettings, redis: Redis, engine: AsyncEngine) -> Consumer:
    consumer = Consumer(redis, engine, settings)
    await consumer._create_group()
    return consumer


async def send(redis: Redis, stream: str, *events: TraceEvent | str) -> None:
    for event in events:
        body = event if isinstance(event, str) else event.model_dump_json()
        await redis.xadd(stream, {FIELD: body})


async def stored(engine: AsyncEngine) -> list[str]:
    async with engine.connect() as db:
        rows = await db.scalars(select(RequestTrace.request_id).order_by(RequestTrace.id))
        return list(rows)


async def test_duplicates_are_stored_once(
    worker: Consumer, redis: Redis, engine: AsyncEngine, settings: TraceWorkerSettings
) -> None:
    one, two = make_event(), make_event()
    await send(redis, settings.trace_stream, one, one, two)
    assert await worker.run_once() == 3
    await send(redis, settings.trace_stream, one)
    assert await worker.run_once() == 1
    assert await stored(engine) == [one.request_id, two.request_id]
    await worker.reporter.send(redis, 5)
    pipeline = await read_pipeline(redis, settings.trace_stream)
    assert pipeline.totals == {"duplicates": 2, "stored": 2}
    assert (pipeline.waiting, pipeline.in_progress, pipeline.oldest_seconds) == (0, 0, None)
    async with engine.connect() as db:
        row = (await db.execute(select(RequestTrace.__table__).limit(1))).one()
    assert row.cost_inr == Decimal("0.0123") and row.attempts[0]["cost_inr"] == "0.0123"


async def test_a_batch_left_by_a_crashed_worker_is_taken_over(
    redis: Redis, engine: AsyncEngine, settings: TraceWorkerSettings
) -> None:
    quick = settings.model_copy(update={"trace_claim_idle_seconds": 0.05})
    first, second = Consumer(redis, engine, quick), Consumer(redis, engine, quick)
    await first._create_group()
    events = [make_event() for _ in range(3)]
    await send(redis, settings.trace_stream, *events)

    async def crash(entry_ids: list[str]) -> None:
        raise SystemExit  # the rows are committed, but Redis never hears about it

    first._finish = crash  # type: ignore[method-assign]
    with pytest.raises(SystemExit):
        await first.run_once()
    pipeline = await read_pipeline(redis, settings.trace_stream)
    assert (pipeline.waiting, pipeline.in_progress) == (0, 3), "not acknowledged"
    await asyncio.sleep(0.1)
    assert await second.run_once() == 3
    assert await stored(engine) == [e.request_id for e in events], "and still stored once"
    assert await redis.xlen(settings.trace_stream) == 0


async def test_nothing_is_acknowledged_before_it_is_committed(
    worker: Consumer, redis: Redis, settings: TraceWorkerSettings
) -> None:
    dead = create_async_engine("postgresql+asyncpg://nobody@127.0.0.1:1/none")
    good, worker._engine = worker._engine, dead
    event = make_event()
    await send(redis, settings.trace_stream, event)
    storing = asyncio.create_task(worker.run_once())
    async with asyncio.timeout(10):
        while worker.state()["database"] == "ok":  # noqa: ASYNC110
            await asyncio.sleep(0.02)
    assert (await redis.xpending(settings.trace_stream, GROUP))["pending"] == 1
    worker._engine = good  # the database is back, and the same worker carries on by itself
    assert await asyncio.wait_for(storing, 10) == 1
    assert await stored(good) == [event.request_id]
    assert worker.state()["database"] == "ok"
    await dead.dispose()


async def test_poison_is_set_aside_and_the_rest_is_stored(
    worker: Consumer, redis: Redis, engine: AsyncEngine, settings: TraceWorkerSettings
) -> None:
    stream = settings.trace_stream
    before, after = make_event(), make_event()
    refused = make_event(requested_model="a\0b")  # valid here, but PostgreSQL cannot store it
    wrong = json.dumps({"request_id": "raj@example.com"})
    await send(redis, stream, before, "{not json", wrong, refused, after)
    await redis.xadd(stream, {"other": "field"})
    assert await worker.run_once() == 6
    assert await stored(engine) == [before.request_id, after.request_id]
    assert await redis.xlen(stream) == 0
    aside: Any = await redis.xrange(f"{stream}:quarantine")
    reasons = [fields["reason"] for _, fields in aside]
    assert reasons == ["unreadable"] * 3 + ["refused_by_database"]
    assert "raj@" not in str(aside)


async def test_an_entry_that_keeps_stopping_workers_is_set_aside(
    redis: Redis, engine: AsyncEngine, settings: TraceWorkerSettings
) -> None:
    changes = {"trace_claim_idle_seconds": 0.001, "trace_max_deliveries": 3}
    worker = Consumer(redis, engine, settings.model_copy(update=changes))
    await worker._create_group()
    await send(redis, settings.trace_stream, make_event())
    good, handled = worker._store, []

    async def stop(entries: Any) -> None:
        handled.append(entries)
        raise SystemExit

    worker._store = stop  # type: ignore[method-assign]
    for _ in range(3):
        worker._next_claim = 0
        with pytest.raises(SystemExit):
            await worker.run_once()
        await asyncio.sleep(0.01)
    worker._store, worker._next_claim = good, 0  # type: ignore[method-assign]
    await worker.run_once()
    aside: Any = await redis.xrange(f"{settings.trace_stream}:quarantine")
    assert [fields["reason"] for _, fields in aside] == ["too_many_deliveries"]
    assert len(handled) == 3 and await redis.xlen(settings.trace_stream) == 0


async def test_old_traces_expire(
    worker: Consumer, redis: Redis, engine: AsyncEngine, settings: TraceWorkerSettings
) -> None:
    old = make_event(started_at=datetime.now(UTC) - timedelta(days=31))
    recent = make_event(started_at=datetime.now(UTC) - timedelta(days=29))
    await send(redis, settings.trace_stream, old, recent)
    await worker.run_once()
    assert await worker.purge() == 1
    assert await stored(engine) == [recent.request_id]


def test_a_worker_that_was_down_catches_up(
    settings: TraceWorkerSettings, stream: Stream, gateway: Gateway, upstream: Upstream
) -> None:
    """The whole path, with a stopped worker, a restart and Redis losing its data."""
    # A worker that is stopped while it waits for work may still be handed an entry by Redis.
    settings = settings.model_copy(update={"trace_claim_idle_seconds": 1})
    upstream.reply = answer()
    [key] = gateway.team()

    def traces() -> list[str]:
        return [row.request_id for row in gateway.rows(RequestTrace)]

    sent = [gateway.post(key).headers["x-request-id"] for _ in range(3)]
    stream.events(3)
    assert traces() == [], "no worker yet, and no answer waited for one"
    for _ in range(2):
        server, _ = serve(create_worker(settings))
        eventually(lambda: traces() == sent)
        eventually(lambda: stream.redis.xlen(stream.name) == 0)
        stream.redis.delete(stream.name)  # also removes the consumer group
        sent.append(gateway.post(key).headers["x-request-id"])
        eventually(lambda: traces() == sent, limit=15)
        server.should_exit = True
        eventually(lambda: "worker" not in str(stream.redis.hkeys(f"{stream.name}:instances")))
        sent.append(gateway.post(key).headers["x-request-id"])
