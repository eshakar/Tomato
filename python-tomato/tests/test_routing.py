"""Model choice, failover and the shared circuit breaker.

Time is controlled: the same fake clock drives the dispatcher, its waits and the breaker. Providers
are scripted. Redis is the fake locally and a real server in CI.
"""

import asyncio
import json
import uuid
from collections.abc import AsyncGenerator, AsyncIterator
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
from typing import Any

import pytest
from redis.asyncio import Redis

from apps.gateway.chat_request import parse_chat_request
from apps.gateway.directory import TeamContext
from apps.gateway.dispatch import TRANSIENT, Answer, Dispatcher
from apps.gateway.errors import GatewayError
from apps.gateway.guardrails import guard
from apps.gateway.health import TTFT_MIN_SAMPLES, Permit, ProviderHealth
from apps.gateway.metering import Billing
from apps.gateway.providers.types import (
    Completion,
    Delta,
    FailureKind,
    ProviderCall,
    ProviderError,
)
from apps.gateway.routing import Route, parse_chaos, plan_route
from shared.catalog import Catalog, ModelSpec, load_catalog
from shared.config import GatewaySettings
from shared.providers import ProviderName
from shared.teams import RouteStrategy, TeamConfig, TeamKind
from tests.conftest import FreeLedger

CATALOG = load_catalog()
OSS20, LITE, FLASH, OSS120 = (
    "openai/gpt-oss-20b",
    "gemini-3.5-flash-lite",
    "gemini-3.8-flash",
    "openai/gpt-oss-120b",
)
GROQ, GEMINI = ProviderName.GROQ, ProviderName.GEMINI
DECEMBER, JANUARY = date(2026, 12, 31), date(2027, 1, 1)
CHEAPEST, FASTEST, BEST = RouteStrategy
TOOLS = [{"type": "function", "function": {"name": "f"}}]


def _limited(model: ModelSpec) -> ModelSpec:
    """Every model in the catalogue uses tools at every effort, so the paths that exclude a model
    for those reasons are tested on a copy: gpt-oss-20b without low effort, gpt-oss-120b without
    tools."""
    if model.id == OSS20:
        return model.model_copy(update={"reasoning_efforts": ("medium", "high")})
    if model.id == OSS120:
        return model.model_copy(update={"tools": False})
    return model


LIMITED = CATALOG.model_copy(update={"models": tuple(_limited(m) for m in CATALOG.models)})


TEAM = TeamContext(
    team_id=uuid.uuid4(),
    team_name="t",
    team_kind=TeamKind.STANDARD,
    key_id=uuid.uuid4(),
    key_prefix="tmt_test",
    config_version=1,
    config=TeamConfig(),
    valid_until=None,
)


def spec(name: str) -> ModelSpec:
    model = CATALOG.find(name)
    assert model
    return model


def plan(
    strategy: RouteStrategy = CHEAPEST,
    allowed: list[str] | None = None,
    ttft: dict[str, float] | None = None,
    today: date = DECEMBER,
    chaos: ProviderName | None = None,
    catalog: Catalog = CATALOG,
    **body: Any,
) -> Route:
    request = {"messages": [{"role": "user", "content": "hi"}]} | body
    return plan_route(
        catalog,
        parse_chat_request(json.dumps(request).encode()),
        strategy=strategy,
        allowed=allowed or [],
        measured_ttft_ms=ttft or {},
        today=today,
        chaos=chaos,
    )


def order(route: Route) -> list[str]:
    return [model.id for model in route.ranked]


def skipped(route: Route) -> dict[str, str]:
    return {note["model"]: note["skipped"] for note in route.considered if "skipped" in note}


# Ranking


def test_each_strategy_ranks_by_its_own_measure() -> None:
    assert order(plan(CHEAPEST)) == [OSS20, OSS120, LITE, FLASH]
    # Assumed speeds: 300, 500, 500 and 900 ms. The two at 500 ms are ordered by cost.
    assert order(plan(FASTEST)) == [OSS20, OSS120, LITE, FLASH]
    measured = {LITE: 100.0, FLASH: 200.0, OSS20: 300.0, OSS120: 400.0}
    assert order(plan(FASTEST, ttft=measured)) == [LITE, FLASH, OSS20, OSS120]
    assert order(plan(BEST)) == [OSS120, FLASH, OSS20, LITE]


def test_cost_is_estimated_in_rupees_from_dated_prices() -> None:
    note = plan(CHEAPEST, max_tokens=100).considered[0]
    tokens = parse_chat_request(b'{"messages":[{"role":"user","content":"hi"}]}')
    # gpt-oss-20b: 0.17 USD per million in and 0.36 out, at INR 92.213
    usd = (tokens.estimated_input_tokens * Decimal("0.17") + 100 * Decimal("0.36")) / 1_000_000
    assert (note["model"], note["estimated_inr"]) == (OSS20, f"{usd * Decimal('92.213'):.6f}")
    december, january = (
        next(n for n in plan(CHEAPEST, today=day).considered if n["model"] == FLASH)
        for day in (DECEMBER, JANUARY)
    )
    assert float(january["estimated_inr"]) == pytest.approx(
        2 * float(december["estimated_inr"]), abs=2e-6
    )


def test_measured_speed_replaces_the_assumed_one() -> None:
    route = plan(FASTEST, ttft={OSS20: 120, LITE: 480})
    assert order(route)[:2] == [OSS20, LITE]
    sources = {note["model"]: note["ttft_source"] for note in route.considered}
    assert (sources[OSS20], sources[OSS120]) == ("measured", "assumed")


def test_ties_break_the_same_way_every_time() -> None:
    same_speed = dict.fromkeys([OSS120, FLASH, LITE, OSS20], 300.0)
    assert order(plan(FASTEST, ttft=same_speed)) == [OSS20, OSS120, LITE, FLASH], "by cost"
    nearly = {OSS20: 304.0, LITE: 300.0, FLASH: 299.0, OSS120: 301.0}
    assert order(plan(FASTEST, ttft=nearly))[0] == OSS20, "a few ms is noise"


def test_a_known_model_leads_only_if_it_is_suitable() -> None:
    assert order(plan(model=OSS120)) == [OSS120, OSS20, LITE, FLASH]
    assert order(plan(model="groq/openai/gpt-oss-120b"))[0] == OSS120
    assert order(plan(model="gpt-oss-120b"))[0] == OSS120, "Groq's name without openai/"
    assert order(plan(model=OSS120, allowed=[LITE, FLASH])) == [LITE, FLASH]
    assert order(plan(model=OSS120, tools=TOOLS))[0] == OSS120
    assert order(plan(model=OSS120, tools=TOOLS, catalog=LIMITED)) == [OSS20, LITE, FLASH]
    assert order(plan(model="nobody-has-this")) == order(plan(model="auto"))


def test_every_exclusion_has_a_reason() -> None:
    route = plan(
        tools=TOOLS, reasoning_effort="low", allowed=[OSS20, OSS120, FLASH], catalog=LIMITED
    )
    assert order(route) == [FLASH]
    assert skipped(route) == {
        OSS20: "reasoning_effort_not_supported",
        LITE: "not_allowed_for_team",
        OSS120: "no_tool_support",
    }
    long = plan(messages=[{"role": "user", "content": "word " * 780_000}])  # about 975,000 tokens
    assert skipped(long) == dict.fromkeys([OSS20, OSS120], "context_window_too_small")
    with pytest.raises(GatewayError) as caught:
        plan(allowed=[OSS120], tools=TOOLS, catalog=LIMITED)
    assert (caught.value.status, caught.value.code) == (400, "no_compatible_model")


def test_the_record_never_repeats_free_text() -> None:
    route = plan(model="canary-name", messages=[{"role": "user", "content": "canary-text"}])
    assert "canary" not in json.dumps(route.record()) + str(route.headers())
    assert route.record()["requested"] == "unknown"


# Chaos header


def test_chaos_header_parsing() -> None:
    assert parse_chaos("fail-provider=groq", enabled=True) is GROQ
    assert parse_chaos(" Fail-Provider = GEMINI ", enabled=True) is GEMINI
    assert parse_chaos(None, enabled=True) is None
    for bad in ("fail-provider=azure", "fail-provider=", "groq", "slow-provider=openai"):
        assert parse_chaos(bad, enabled=False) is None, "no effect at all when disabled"
        with pytest.raises(GatewayError) as caught:
            parse_chaos(bad, enabled=True)
        assert caught.value.code == "invalid_chaos_header"


# Failover, with a controlled clock


class Clock:
    def __init__(self) -> None:
        self.now = 1_000_000.0
        self.waits: list[float] = []

    def __call__(self) -> float:
        return self.now

    def ms(self) -> int:
        return round(self.now * 1000)

    async def sleep(self, seconds: float) -> None:
        self.waits.append(seconds)
        self.now += seconds


Step = FailureKind | ProviderError | str


@dataclass
class Scripted:
    """Both providers at once. Each model works through its steps, then repeats the last one."""

    clock: Clock
    steps: dict[str, list[Step]]
    seconds: float = 0
    calls: list[str] = field(default_factory=list)
    closed: int = 0

    async def complete(self, call: ProviderCall) -> Completion:
        text = await self._step(call)
        return Completion(content=text, refusal=None, finish_reason="stop", usage=None)

    async def stream(self, call: ProviderCall) -> AsyncGenerator[Delta]:
        try:
            yield Delta(content=await self._step(call))
            yield Delta(finish_reason="stop")
        finally:
            self.closed += 1

    async def _step(self, call: ProviderCall) -> str:
        self.calls.append(call.model.id)
        self.clock.now += self.seconds
        steps = self.steps.get(call.model.id, ["ok"])
        step = steps.pop(0) if len(steps) > 1 else steps[0]
        if step == "hang":
            await asyncio.Event().wait()
        if isinstance(step, FailureKind):
            raise ProviderError(call.model.provider, step)
        if isinstance(step, ProviderError):
            raise step
        return step


@dataclass
class Rig:
    clock: Clock
    settings: GatewaySettings
    redis: Redis
    prefix: str = field(default_factory=lambda: f"test:{uuid.uuid4().hex}")
    ledger: FreeLedger = field(default_factory=FreeLedger)

    def gateway(self) -> ProviderHealth:
        """Another gateway process sharing the same Redis."""
        return ProviderHealth(self.redis, self.settings, clock_ms=self.clock.ms, prefix=self.prefix)

    async def run(
        self, provider: Scripted, route: Route, *, stream: bool = False, deadline: float = 300
    ) -> Answer:
        dispatcher = Dispatcher(
            {name: provider for name in ProviderName},  # type: ignore[misc]
            self.gateway(),
            self.settings,
            Billing(self.ledger, CATALOG, self.settings).meter(TEAM, "req_test"),
            clock=self.clock,
            sleep=self.clock.sleep,
            jitter=lambda: 1.0,
        )
        body = {"messages": [{"role": "user", "content": "hi"}], "stream": stream}
        chat, _ = await guard(parse_chat_request(json.dumps(body).encode()), [])
        return await dispatcher.run(route, chat, self.clock.now + deadline)

    def scripted(self, seconds: float = 0, **steps: list[Step]) -> Scripted:
        names = {"oss20": OSS20, "lite": LITE, "flash": FLASH, "oss120": OSS120}
        return Scripted(self.clock, {names[k]: v for k, v in steps.items()}, seconds)


@pytest.fixture
async def rig(redis_url: str, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Rig]:
    monkeypatch.setenv("TOMATO_DATABASE_URL", "postgresql+asyncpg://nobody@127.0.0.1:1/none")
    monkeypatch.setenv("TOMATO_REDIS_URL", redis_url)
    monkeypatch.setenv("TOMATO_PORT", "8000")
    redis = Redis.from_url(redis_url, decode_responses=True)
    settings = GatewaySettings()
    # Slow test machines must not be mistaken for an unavailable Redis.
    yield Rig(Clock(), settings.model_copy(update={"health_timeout_seconds": 5.0}), redis)
    await redis.aclose()


def outcomes(route: Route) -> list[tuple[str, str]]:
    return [(attempt.model.id, attempt.outcome) for attempt in route.attempts]


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("kind", sorted(TRANSIENT))
async def test_each_transient_failure_moves_to_the_other_provider_at_once(
    rig: Rig, kind: FailureKind, stream: bool
) -> None:
    provider, route = rig.scripted(oss20=[kind]), plan()
    answer = await rig.run(provider, route, stream=stream)
    assert answer.model.id == LITE
    assert outcomes(route) == [(OSS20, kind.value), (LITE, "ok")]
    assert rig.clock.waits == [], "no waiting while another model is untried"


async def test_bad_credentials_fall_over_without_a_retry_or_a_health_mark(rig: Rig) -> None:
    for _ in range(8):
        route = plan(allowed=[OSS20, LITE])
        await rig.run(rig.scripted(oss20=[FailureKind.CREDENTIALS]), route)
        assert outcomes(route) == [(OSS20, "credentials"), (LITE, "ok")]
    with pytest.raises(GatewayError) as caught:
        await rig.run(rig.scripted(oss20=[FailureKind.CREDENTIALS]), plan(allowed=[OSS20]))
    assert (caught.value.status, caught.value.code) == (502, "provider_misconfigured")


async def test_client_mistakes_are_not_retried_or_counted(rig: Rig) -> None:
    for _ in range(8):
        provider = rig.scripted(oss20=[FailureKind.REJECTED])
        with pytest.raises(ProviderError):
            await rig.run(provider, plan())
        assert provider.calls == [OSS20]
    assert (await rig.gateway().acquire(spec(OSS20))).allowed


async def test_another_provider_comes_before_a_second_model_of_the_failed_one(rig: Rig) -> None:
    route = plan(model=OSS120)  # the large model, then the small one by price: both Groq
    await rig.run(rig.scripted(oss120=[FailureKind.CONNECTION]), route)
    assert outcomes(route) == [(OSS120, "connection"), (LITE, "ok")]


async def test_retries_back_off_and_stop_at_the_budget(rig: Rig) -> None:
    provider, route = rig.scripted(oss20=[FailureKind.UNAVAILABLE]), plan(allowed=[OSS20])
    with pytest.raises(GatewayError) as caught:
        await rig.run(provider, route)
    assert (caught.value.status, caught.value.code) == (503, "all_providers_unavailable")
    assert provider.calls == [OSS20] * 4
    assert rig.clock.waits == pytest.approx([0.25, 0.5, 1.0])


async def test_all_down_is_a_503_after_trying_every_model(rig: Rig) -> None:
    down: list[Step] = [FailureKind.UNAVAILABLE]
    provider = rig.scripted(oss20=down, lite=down, flash=down, oss120=down)
    with pytest.raises(GatewayError) as caught:
        await rig.run(provider, plan())
    assert caught.value.status == 503
    assert sorted(provider.calls) == sorted([OSS20, LITE, FLASH, OSS120])


async def test_retry_after_is_honoured_when_short_and_not_when_long(rig: Rig) -> None:
    def limited(seconds: float) -> ProviderError:
        return ProviderError(GROQ, FailureKind.RATE_LIMITED, retry_after=seconds)

    await rig.run(rig.scripted(oss20=[limited(3), "ok"]), plan(allowed=[OSS20]))
    assert rig.clock.waits == [3]
    provider = rig.scripted(oss20=[limited(40)])
    with pytest.raises(GatewayError) as caught:
        await rig.run(provider, plan(allowed=[OSS20]))
    assert provider.calls == [OSS20], "waiting 40 s is not feasible"
    assert caught.value.headers == {"Retry-After": "40"}


async def test_the_deadline_covers_every_attempt_and_wait(rig: Rig) -> None:
    provider = rig.scripted(seconds=4, oss20=[FailureKind.TIMEOUT])
    started = rig.clock.now
    with pytest.raises(GatewayError):
        await rig.run(provider, plan(allowed=[OSS20]), deadline=8.4)
    assert len(provider.calls) == 2, "the next wait would pass the deadline"
    assert rig.clock.now - started <= 8.4


@pytest.mark.parametrize(("chaos", "expected"), [(GROQ, LITE), (GEMINI, OSS20)])
async def test_chaos_skips_a_provider_for_one_request_only(
    rig: Rig, chaos: ProviderName, expected: str
) -> None:
    preferred = OSS20 if chaos is GROQ else LITE
    for _ in range(8):  # more than enough to open a breaker, if chaos counted
        provider, route = rig.scripted(), plan(model=preferred, chaos=chaos)
        assert (await rig.run(provider, route)).model.id == expected
        assert outcomes(route) == [(preferred, "chaos"), (expected, "ok")]
        assert all(spec(name).provider is not chaos for name in provider.calls)
    clean = plan(model=preferred)
    assert (await rig.run(rig.scripted(), clean)).model.id == preferred


async def test_chaos_provider_is_not_used_even_when_the_other_one_is_down(rig: Rig) -> None:
    provider = rig.scripted(lite=[FailureKind.UNAVAILABLE], flash=[FailureKind.UNAVAILABLE])
    with pytest.raises(GatewayError) as caught:
        await rig.run(provider, plan(chaos=GROQ))
    assert caught.value.status == 503
    assert set(provider.calls) == {LITE, FLASH}
    with pytest.raises(GatewayError) as caught:
        await rig.run(rig.scripted(), plan(allowed=[OSS20], chaos=GROQ))
    assert caught.value.status == 503


async def test_streams_that_fail_before_output_are_closed_before_the_next(rig: Rig) -> None:
    provider = rig.scripted(oss20=[FailureKind.TIMEOUT])
    answer = await rig.run(provider, plan(), stream=True)
    assert provider.closed == 1
    assert answer.first == Delta(content="ok") and answer.rest
    assert [delta async for delta in answer.rest] == [Delta(finish_reason="stop")]


# Money


async def test_every_call_is_reserved_first_and_closed_once(rig: Rig) -> None:
    refused = ProviderError(GROQ, FailureKind.UNAVAILABLE, status=500)
    unsent = ProviderError(GEMINI, FailureKind.CONNECTION, unsent=True)
    provider = rig.scripted(oss20=[refused], lite=[unsent])
    # After a failure the next attempt goes to the other provider. gpt-oss-120b answers,
    # without reporting usage.
    await rig.run(provider, plan())
    assert rig.ledger.events == [
        (OSS20, "reserved"),
        (OSS20, "released"),
        (LITE, "reserved"),
        (LITE, "released"),
        (OSS120, "reserved"),
        (OSS120, "pending"),
    ]
    rig.ledger.events.clear()
    with pytest.raises(GatewayError):
        timing_out = rig.scripted(oss120=[FailureKind.TIMEOUT])
        await rig.run(timing_out, plan(allowed=[OSS120]), deadline=0.1)
    assert rig.ledger.events == [(OSS120, "reserved"), (OSS120, "pending")], (
        "a timeout may be billed"
    )


async def test_a_retry_that_no_longer_fits_is_not_made(rig: Rig) -> None:
    rig.ledger.refuse = {LITE, FLASH, OSS120}
    provider, route = rig.scripted(oss20=[FailureKind.CREDENTIALS]), plan()
    with pytest.raises(GatewayError) as caught:
        await rig.run(provider, route)
    assert (caught.value.status, caught.value.code) == (429, "budget_exceeded")
    assert provider.calls == [OSS20] and route.record()["over_limit"] == [LITE, FLASH, OSS120]


async def test_a_probe_that_cannot_be_afforded_gives_its_lease_back(rig: Rig) -> None:
    await fail(rig.gateway(), 5)
    rig.clock.now += 30
    rig.ledger.refuse = {OSS20}
    with pytest.raises(GatewayError):
        await rig.run(rig.scripted(), plan(allowed=[OSS20]))
    assert (await rig.gateway().acquire(spec(OSS20))).probe


# Circuit breaker


async def fail(health: ProviderHealth, times: int, permit: Permit | None = None) -> None:
    for _ in range(times):
        await health.failed(spec(OSS20), permit or Permit(allowed=True))


async def test_breaker_opens_recovers_and_reopens(rig: Rig) -> None:
    first, second = rig.gateway(), rig.gateway()
    await fail(first, 4)
    assert (await second.acquire(spec(OSS20))).allowed, "four failures are not enough"
    await fail(second, 1)
    refused = await first.acquire(spec(OSS20))
    assert not refused.allowed and refused.retry_after == 30, "gateways share the count"
    assert (await first.acquire(spec(OSS120))).allowed, "other models are unaffected"

    rig.clock.now += 29.9
    assert not (await first.acquire(spec(OSS20))).allowed
    rig.clock.now += 0.1
    permits = await asyncio.gather(
        *((first, second)[i % 2].acquire(spec(OSS20)) for i in range(20))
    )
    probes = [permit for permit in permits if permit.allowed]
    assert len(probes) == 1 and probes[0].probe, "exactly one request may probe"

    await fail(first, 1, probes[0])
    assert (await second.acquire(spec(OSS20))).retry_after == 30, "a failed probe reopens it"
    rig.clock.now += 30
    probe = await second.acquire(spec(OSS20))
    await second.succeeded(spec(OSS20), probe)
    after = [await first.acquire(spec(OSS20)) for _ in range(3)]
    assert all(p.allowed and p.probe is None for p in after), "success closes it"
    await fail(first, 4)
    assert (await first.acquire(spec(OSS20))).allowed, "the count starts again from zero"


async def test_only_failures_inside_the_window_count(rig: Rig) -> None:
    health = rig.gateway()
    await fail(health, 4)
    rig.clock.now += 30
    await fail(health, 4)
    assert (await health.acquire(spec(OSS20))).allowed


async def test_late_results_and_lost_probes(rig: Rig) -> None:
    health = rig.gateway()
    await fail(health, 5)
    rig.clock.now += 20
    await fail(health, 5)  # requests sent before it opened
    rig.clock.now += 10
    lost = await health.acquire(spec(OSS20))
    assert lost.probe, "late failures did not extend the pause"
    await health.succeeded(spec(OSS20), Permit(allowed=True))
    assert not (await health.acquire(spec(OSS20))).allowed, "only the probe may close it"
    rig.clock.now += rig.settings.provider_response_timeout_seconds + 10
    replacement = await health.acquire(spec(OSS20))
    assert replacement.probe, "a probe that never reports loses its lease"
    await health.succeeded(spec(OSS20), lost)
    assert not (await health.acquire(spec(OSS20))).allowed, "the old probe no longer counts"
    await health.released(spec(OSS20), replacement)
    assert (await health.acquire(spec(OSS20))).probe, "a released probe can be taken at once"


async def test_an_open_breaker_is_skipped_and_its_model_returns_after_recovery(rig: Rig) -> None:
    await fail(rig.gateway(), 5)
    provider, route = rig.scripted(), plan()
    assert (await rig.run(provider, route)).model.id == OSS120
    assert route.record()["breaker_open"] == [OSS20] and provider.calls == [OSS120]
    with pytest.raises(GatewayError) as caught:
        await rig.run(rig.scripted(), plan(allowed=[OSS20]))
    assert (caught.value.status, caught.value.headers) == (503, {"Retry-After": "30"})
    rig.clock.now += 30
    assert (await rig.run(rig.scripted(), plan())).model.id == OSS20


async def test_a_cancelled_probe_gives_its_lease_back(rig: Rig) -> None:
    await fail(rig.gateway(), 5)
    rig.clock.now += 30
    provider, route = rig.scripted(oss20=["hang"]), plan(allowed=[OSS20])
    task = asyncio.create_task(rig.run(provider, route))
    async with asyncio.timeout(10):
        while not provider.calls:  # noqa: ASYNC110
            await asyncio.sleep(0.01)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert outcomes(route) == [(OSS20, "cancelled")]
    assert (await rig.gateway().acquire(spec(OSS20))).probe


async def test_first_token_times_need_enough_recent_samples(rig: Rig) -> None:
    health, models = rig.gateway(), list(CATALOG.models)
    for value in range(TTFT_MIN_SAMPLES - 1):
        await health.record_first_token(spec(OSS20), 100 + value)
    assert await health.first_token_ms(models) == {}
    await health.record_first_token(spec(OSS20), 9000)
    assert await rig.gateway().first_token_ms(models) == {OSS20: 102}, "one outlier has no effect"
    rig.clock.now += 10 * 60
    assert await health.first_token_ms(models) == {}


async def test_losing_redis_never_stops_requests(rig: Rig) -> None:
    dead = Redis.from_url("redis://127.0.0.1:1/0", decode_responses=True)
    health = ProviderHealth(dead, rig.settings.model_copy(update={"health_timeout_seconds": 0.2}))
    assert await health.acquire(spec(OSS20)) == Permit(allowed=True)
    await fail(health, 5)
    assert (await health.acquire(spec(OSS20))).allowed
    assert await health.first_token_ms([spec(OSS20)]) == {}
    await dead.aclose()


async def test_redis_clock_is_used_without_a_test_clock(rig: Rig) -> None:
    quick = rig.settings.model_copy(
        update={"breaker_open_seconds": 0.2, "breaker_failure_threshold": 1}
    )
    health = ProviderHealth(rig.redis, quick, prefix=rig.prefix)
    await fail(health, 1)
    refused = await health.acquire(spec(OSS20))
    assert not refused.allowed and 0 < (refused.retry_after or 0) <= 0.2
    await asyncio.sleep(0.25)
    assert (await health.acquire(spec(OSS20))).probe
