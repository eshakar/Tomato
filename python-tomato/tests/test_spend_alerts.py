"""Spend alerts: a team hears once a month per threshold, at its webhook, when spending crosses
a share of its monthly budget (docs/superpowers/specs/2026-12-24-spend-alerts-design.md)."""

import asyncio
import ipaddress
import json
import time
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any
from zoneinfo import ZoneInfo

import pytest
from pydantic import ValidationError
from redis import Redis
from redis.asyncio import Redis as AsyncRedis
from sqlalchemy import insert, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, create_async_engine

from apps.trace_worker.alerts import Alerts
from shared.alert_marks import mark_refused, refused_key
from shared.billing import Period
from shared.config import ServiceSettings, TraceWorkerSettings
from shared.keys import hash_key
from shared.models import ApiKey, SpendAccount, SpendAlert, SpendAlertSettings, Team
from shared.teams import TeamConfig
from shared.webhooks import Address, CheckedAddress, sign
from tests.conftest import Gateway, Upstream, answer, code

pytestmark = pytest.mark.integration
TEAM = uuid.UUID("5a5a5a5a-0000-4000-8000-000000000001")
MONTH = date(2026, 12, 1)


@pytest.fixture
async def engine(migrated_database: str) -> AsyncIterator[AsyncEngine]:
    engine = create_async_engine(migrated_database)
    async with engine.begin() as db:
        config = TeamConfig(monthly_budget_inr=Decimal(50)).model_dump()
        await db.execute(
            insert(Team), [{"id": TEAM, "name": "Alerted", "kind": "standard"} | config]
        )
    yield engine
    await engine.dispose()


def alert(threshold: int | None, *, test: bool = False) -> dict[str, object]:
    return {
        "id": uuid.uuid4(),
        "team_id": TEAM,
        "period": MONTH,
        "threshold": threshold,
        "test": test,
        "spent_inr": Decimal(40),
        "budget_inr": Decimal(50),
    }


async def test_alerts_fire_once_a_month_by_index(engine: AsyncEngine) -> None:
    async with engine.begin() as db:
        await db.execute(insert(SpendAlert), [alert(80), alert(100)])
        await db.execute(insert(SpendAlert), [alert(None, test=True), alert(None, test=True)])
    with pytest.raises(IntegrityError):
        async with engine.begin() as db:
            await db.execute(insert(SpendAlert), [alert(80)])


def test_private_webhooks_are_refused_when_deployed(monkeypatch: pytest.MonkeyPatch) -> None:
    for name, value in {
        "TOMATO_DATABASE_URL": "postgresql+asyncpg://u:p@localhost/db",
        "TOMATO_REDIS_URL": "redis://localhost:6379/0",
        "TOMATO_PORT": "8000",
    }.items():
        monkeypatch.setenv(name, value)
    assert ServiceSettings().private_webhooks_allowed, "local runs may post to a local receiver"
    monkeypatch.setenv("TOMATO_WEBHOOK_ALLOW_PRIVATE", "false")
    assert not ServiceSettings().private_webhooks_allowed
    monkeypatch.setenv("TOMATO_ENV", "evaluator")
    monkeypatch.setenv("TOMATO_PROVIDER_MODE", "real")
    monkeypatch.delenv("TOMATO_WEBHOOK_ALLOW_PRIVATE")
    assert not ServiceSettings().private_webhooks_allowed
    monkeypatch.setenv("TOMATO_WEBHOOK_ALLOW_PRIVATE", "true")
    with pytest.raises(ValidationError, match="TOMATO_WEBHOOK_ALLOW_PRIVATE=true is not allowed"):
        ServiceSettings()


def team_of(gateway: Gateway, key: str) -> uuid.UUID:
    found: uuid.UUID = next(r.team_id for r in gateway.rows(ApiKey) if r.key_hash == hash_key(key))
    return found


def test_a_budget_refusal_is_marked_for_the_month(
    gateway: Gateway, upstream: Upstream, redis_url: str
) -> None:
    upstream.reply = answer()
    broke = gateway.team(monthly_budget_inr=0)[0]
    capped = gateway.team(monthly_token_cap=1)[0]
    assert code(gateway.post(broke)) == (429, "budget_exceeded")
    assert code(gateway.post(capped)) == (429, "token_cap_exceeded")
    period = Period.at(datetime.now(UTC), ZoneInfo("Asia/Kolkata")).start
    with Redis.from_url(redis_url) as redis:
        deadline = time.monotonic() + 5
        while not redis.exists(refused_key(team_of(gateway, broke), period)):
            assert time.monotonic() < deadline, "the refusal was not marked"
            time.sleep(0.05)
        assert 30 * 86_400 < redis.ttl(refused_key(team_of(gateway, broke), period)) <= 40 * 86_400
        assert not redis.exists(refused_key(team_of(gateway, capped), period)), "budgets only"


# The check and delivery, in the trace worker.

RECEIVER = "https://hooks.example.com/tomato"
NOW = datetime(2026, 12, 20, 6, 30, tzinfo=UTC)


class Sent:
    """Stands in for shared.webhooks.post: records each delivery and answers `status`."""

    def __init__(self, status: str = "204") -> None:
        self.status, self.calls = status, list[tuple[str, bytes, dict[str, str]]]()

    async def __call__(
        self, address: CheckedAddress, body: bytes, headers: dict[str, str], *, seconds: float = 5
    ) -> str:
        self.calls.append((address.url, body, headers))
        await asyncio.sleep(0.01)  # lets another worker run meanwhile
        return self.status


async def public(host: str, port: int) -> list[Address]:
    return [ipaddress.ip_address("93.184.215.14")]


@pytest.fixture
def worker_settings(
    monkeypatch: pytest.MonkeyPatch, migrated_database: str, redis_url: str
) -> TraceWorkerSettings:
    for name, value in {
        "TOMATO_DATABASE_URL": migrated_database,
        "TOMATO_REDIS_URL": redis_url,
        "TOMATO_PORT": "8000",
        "TOMATO_WEBHOOK_ALLOW_PRIVATE": "false",
    }.items():
        monkeypatch.setenv(name, value)
    return TraceWorkerSettings()


async def setup_alerts(
    engine: AsyncEngine,
    *,
    thresholds: list[int],
    spent: str,
    url: str | None = RECEIVER,
    enabled: bool = True,
) -> None:
    async with engine.begin() as db:
        await db.execute(
            insert(SpendAlertSettings),
            [
                {
                    "team_id": TEAM,
                    "thresholds": thresholds,
                    "webhook_url": url,
                    "signing_secret": "whsec_test",
                    "enabled": enabled,
                }
            ],
        )
        await db.execute(
            insert(SpendAccount),
            [
                {
                    "account_id": TEAM,
                    "provider_mode": "fixture",
                    "period": MONTH,
                    "reserved_inr": Decimal(0),
                    "reserved_tokens": 0,
                    "spent_inr": Decimal(spent),
                    "spent_tokens": 0,
                }
            ],
        )


async def made(engine: AsyncEngine) -> list[SpendAlert]:
    async with AsyncSession(engine) as session:
        found = await session.scalars(select(SpendAlert).order_by(SpendAlert.threshold))
        return list(found)


def checker(
    engine: AsyncEngine, settings: TraceWorkerSettings, redis: Any, sent: Sent | None = None
) -> Alerts:
    clock = [NOW]
    alerts = Alerts(
        engine, redis, settings, clock=lambda: clock[0], post=sent or Sent(), resolve=public
    )
    alerts.clock_value = clock  # type: ignore[attr-defined]
    return alerts


@pytest.fixture
async def redis(redis_url: str) -> AsyncIterator[Any]:
    client = AsyncRedis.from_url(redis_url)
    await client.delete(refused_key(TEAM, MONTH))  # left by an earlier test on this worker
    yield client
    await client.aclose()


async def test_each_threshold_fires_once_a_month(
    engine: AsyncEngine, worker_settings: TraceWorkerSettings, redis: Any
) -> None:
    await setup_alerts(engine, thresholds=[50, 80, 100], spent="40")
    alerts = checker(engine, worker_settings, redis)
    assert await alerts.check() == 2, "40 of 50 passes 50% and 80%"
    assert await alerts.check() == 0
    rows = await made(engine)
    assert [(row.threshold, row.spent_inr, row.budget_inr) for row in rows] == [
        (50, Decimal(40), Decimal(50)),
        (80, Decimal(40), Decimal(50)),
    ]
    assert {row.period for row in rows} == {MONTH} and {row.state for row in rows} == {"pending"}


async def test_a_budget_refusal_counts_as_reaching_100_percent(
    engine: AsyncEngine, worker_settings: TraceWorkerSettings, redis: Any
) -> None:
    await setup_alerts(engine, thresholds=[100], spent="10")
    alerts = checker(engine, worker_settings, redis)
    assert await alerts.check() == 0
    await mark_refused(redis, TEAM, MONTH)
    assert await alerts.check() == 1
    assert [(row.threshold, row.spent_inr) for row in await made(engine)] == [(100, Decimal(10))]


async def test_lowering_the_budget_fires_each_passed_threshold_once(
    engine: AsyncEngine, worker_settings: TraceWorkerSettings, redis: Any
) -> None:
    await setup_alerts(engine, thresholds=[50, 80], spent="40")
    async with engine.begin() as db:
        await db.execute(update(Team).where(Team.id == TEAM).values(monthly_budget_inr=100))
    alerts = checker(engine, worker_settings, redis)
    assert await alerts.check() == 0
    async with engine.begin() as db:
        await db.execute(update(Team).where(Team.id == TEAM).values(monthly_budget_inr=45))
    assert await alerts.check() == 2
    assert await alerts.check() == 0


@pytest.mark.parametrize(
    "case", ["no address", "switched off", "zero budget", "no thresholds", "inactive"]
)
async def test_no_alert_without_an_address_or_when_switched_off_or_with_a_zero_budget(
    engine: AsyncEngine, worker_settings: TraceWorkerSettings, redis: Any, case: str
) -> None:
    await setup_alerts(
        engine,
        thresholds=[] if case == "no thresholds" else [50],
        spent="40",
        url=None if case == "no address" else RECEIVER,
        enabled=case != "switched off",
    )
    async with engine.begin() as db:
        if case == "zero budget":
            await db.execute(update(Team).where(Team.id == TEAM).values(monthly_budget_inr=0))
        if case == "inactive":
            await db.execute(update(Team).where(Team.id == TEAM).values(active=False))
    assert await checker(engine, worker_settings, redis).check() == 0


async def test_twenty_parallel_checks_make_one_alert(
    engine: AsyncEngine, worker_settings: TraceWorkerSettings, redis: Any
) -> None:
    await setup_alerts(engine, thresholds=[50, 80], spent="49")
    workers = [checker(engine, worker_settings, redis) for _ in range(20)]
    counts = await asyncio.gather(*(worker.check() for worker in workers))
    assert sum(counts) == 2
    assert [row.threshold for row in await made(engine)] == [50, 80]


async def test_two_workers_deliver_each_alert_once(
    engine: AsyncEngine, worker_settings: TraceWorkerSettings, redis: Any
) -> None:
    await setup_alerts(engine, thresholds=[10, 20, 30], spent="40")
    sent = Sent()
    first, second = (checker(engine, worker_settings, redis, sent) for _ in range(2))
    await first.check()
    await asyncio.gather(first.deliver(), second.deliver())
    ids = [headers["X-Tomato-Alert-Id"] for _, _, headers in sent.calls]
    assert len(ids) == 3 and len(set(ids)) == 3
    rows = await made(engine)
    assert {row.state for row in rows} == {"delivered"}
    assert all(row.attempts == 1 and row.last_result == "204" for row in rows)


class Slow(Sent):
    """A receiver that takes `wait` seconds to answer, and counts posts in flight."""

    def __init__(self, wait: float) -> None:
        super().__init__()
        self.wait, self.in_flight, self.most = wait, 0, 0

    async def __call__(
        self, address: CheckedAddress, body: bytes, headers: dict[str, str], *, seconds: float = 5
    ) -> str:
        self.calls.append((address.url, body, headers))
        self.in_flight += 1
        self.most = max(self.most, self.in_flight)
        try:
            await asyncio.sleep(self.wait)
        finally:
            self.in_flight -= 1
        return self.status


async def test_a_batch_of_slow_receivers_is_posted_at_once(
    engine: AsyncEngine, worker_settings: TraceWorkerSettings, redis: Any
) -> None:
    """One after another, a full batch of slow receivers would outlast its lease,
    and another worker would take the same alerts again."""
    await setup_alerts(engine, thresholds=[10, 20, 30], spent="40")
    slow = Slow(0.3)
    worker = checker(engine, worker_settings, redis, slow)
    await worker.check()
    assert await worker.deliver() == 3
    assert slow.most == 3
    assert {row.state for row in await made(engine)} == {"delivered"}


async def test_an_attempt_that_hangs_is_cut_off_inside_the_lease(
    engine: AsyncEngine,
    worker_settings: TraceWorkerSettings,
    redis: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import apps.trace_worker.alerts as module

    assert module.ATTEMPT_LIMIT < module.LEASE.total_seconds() / 2
    monkeypatch.setattr(module, "ATTEMPT_LIMIT", 0.2)
    await setup_alerts(engine, thresholds=[10], spent="40")
    worker = checker(engine, worker_settings, redis, Slow(60))
    await worker.check()
    started = time.monotonic()
    await worker.deliver()
    assert time.monotonic() - started < 5
    (row,) = await made(engine)
    assert (row.state, row.last_result) == ("pending", "timeout")


async def test_failures_retry_then_give_up_after_a_day(
    engine: AsyncEngine, worker_settings: TraceWorkerSettings, redis: Any
) -> None:
    await setup_alerts(engine, thresholds=[50], spent="40")
    sent = Sent("500")
    alerts = checker(engine, worker_settings, redis, sent)
    clock = alerts.clock_value  # type: ignore[attr-defined]
    await alerts.check()
    async with engine.begin() as db:  # made when the check ran
        await db.execute(update(SpendAlert).values(created_at=NOW, next_attempt_at=NOW))
    waits = []
    for _ in range(30):
        await alerts.deliver()
        (row,) = await made(engine)
        if row.state != "pending":
            break
        waits.append((row.next_attempt_at - clock[0]).total_seconds())
        clock[0] = row.next_attempt_at
    assert waits[:5] == [30, 120, 600, 1800, 3600]
    assert set(waits[4:]) == {3600}
    assert (row.state, row.last_result) == ("failed", "500")
    assert clock[0] - NOW >= timedelta(hours=24) > clock[0] - NOW - timedelta(hours=1)
    assert await alerts.deliver() == 0, "a failed alert is not tried again"


async def test_the_body_and_signature_are_what_the_receiver_checks(
    engine: AsyncEngine, worker_settings: TraceWorkerSettings, redis: Any
) -> None:
    await setup_alerts(engine, thresholds=[80], spent="40")
    sent = Sent()
    alerts = checker(engine, worker_settings, redis, sent)
    await alerts.check()
    await alerts.deliver()
    ((url, body, headers),) = sent.calls
    (row,) = await made(engine)
    assert url == RECEIVER
    assert headers["X-Tomato-Alert-Id"] == str(row.id)
    stamp = headers["X-Tomato-Timestamp"]
    assert stamp == str(int(NOW.timestamp()))
    assert headers["X-Tomato-Signature"] == sign("whsec_test", stamp, body)
    assert json.loads(body) == {
        "type": "spend.threshold",
        "alert_id": str(row.id),
        "team": {"id": str(TEAM), "name": "Alerted"},
        "threshold_percent": 80,
        "spent_inr": "40.00",
        "budget_inr": "50.00",
        "month": "2026-12",
        "sent_at": NOW.isoformat().replace("+00:00", "Z"),
    }


async def test_the_body_has_no_request_text_or_model(
    engine: AsyncEngine, worker_settings: TraceWorkerSettings, redis: Any
) -> None:
    await setup_alerts(engine, thresholds=[50], spent="40")
    sent = Sent()
    alerts = checker(engine, worker_settings, redis, sent)
    await alerts.check()
    await alerts.deliver()
    body = sent.calls[0][1].decode()
    for leaked in ("whsec_test", "model", "prompt", "request_id", "messages", "key"):
        assert leaked not in body


async def test_a_refused_address_is_retried_not_sent(
    engine: AsyncEngine, worker_settings: TraceWorkerSettings, redis: Any
) -> None:
    await setup_alerts(engine, thresholds=[50], spent="40", url="https://127.0.0.1/x")
    sent = Sent()
    alerts = checker(engine, worker_settings, redis, sent)
    await alerts.check()
    await alerts.deliver()
    (row,) = await made(engine)
    assert sent.calls == [] and (row.state, row.last_result) == ("pending", "refused address")
