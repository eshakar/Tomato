"""Requests per minute. Time is controlled. Redis is the fake locally and a real server in CI."""

import asyncio
import uuid
from collections.abc import AsyncIterator, Callable

import pytest
from redis.asyncio import Redis

from apps.gateway.ratelimit import RateLimiter, Turn
from shared.config import GatewaySettings

Make = Callable[[], RateLimiter]


class Clock:
    ms = 1_000_000_000

    def __call__(self) -> int:
        return self.ms


@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest.fixture(params=["redis", "redis is down"])
async def make(
    request: pytest.FixtureRequest, redis_url: str, clock: Clock, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[Make]:
    monkeypatch.setenv("TOMATO_DATABASE_URL", "postgresql+asyncpg://nobody@127.0.0.1:1/none")
    monkeypatch.setenv("TOMATO_REDIS_URL", redis_url)
    monkeypatch.setenv("TOMATO_PORT", "8000")
    settings = GatewaySettings().model_copy(update={"health_timeout_seconds": 5.0})
    url = redis_url if request.param == "redis" else "redis://127.0.0.1:1/0"
    redis = Redis.from_url(url, decode_responses=True)
    prefix = f"test:{uuid.uuid4().hex}"
    yield lambda: RateLimiter(redis, settings, clock_ms=clock, prefix=prefix)
    await redis.aclose()


def refused(turn: Turn) -> int:
    assert not turn.allowed
    return int((turn.refusal().headers or {})["Retry-After"])


async def test_the_window_rolls_instead_of_resetting(make: Make, clock: Clock) -> None:
    limiter, key = make(), uuid.uuid4()
    for offset, left in ((0, 2), (20_000, 1), (40_000, 0)):
        clock.ms = Clock.ms + offset
        turn = await limiter.take(key, 3)
        assert (turn.allowed, turn.remaining) == (True, left)
    clock.ms = Clock.ms + 59_999
    assert refused(await limiter.take(key, 3)) == 1
    clock.ms = Clock.ms + 60_000
    assert (await limiter.take(key, 3)).allowed, "only the first request has left the window"
    assert refused(await limiter.take(key, 3)) == 20, "the next leaves at 80 s"


async def test_refused_requests_do_not_extend_the_wait(make: Make, clock: Clock) -> None:
    limiter, key = make(), uuid.uuid4()
    assert (await limiter.take(key, 1)).allowed
    for _ in range(20):
        clock.ms += 2_000
        await limiter.take(key, 1)
    clock.ms = Clock.ms + 60_000
    assert (await limiter.take(key, 1)).allowed


async def test_each_key_has_its_own_window(make: Make) -> None:
    limiter, first, second = make(), uuid.uuid4(), uuid.uuid4()
    assert (await limiter.take(first, 1)).allowed
    assert not (await limiter.take(first, 1)).allowed
    assert (await limiter.take(second, 1)).allowed


async def test_zero_and_lowered_limits(make: Make, clock: Clock) -> None:
    limiter, key = make(), uuid.uuid4()
    assert refused(await limiter.take(uuid.uuid4(), 0)) == 60
    for _ in range(5):
        assert (await limiter.take(key, 5)).allowed
        clock.ms += 1_000
    # Five in the window and now only two allowed: the fourth must leave first, at 63 s.
    assert refused(await limiter.take(key, 2)) == 58


async def test_a_burst_gets_exactly_its_limit(make: Make) -> None:
    limiter, key = make(), uuid.uuid4()
    turns = await asyncio.gather(*(limiter.take(key, 10) for _ in range(40)))
    assert sum(turn.allowed for turn in turns) == 10


async def test_gateways_share_one_count(make: Make, request: pytest.FixtureRequest) -> None:
    key = uuid.uuid4()
    turns = [await make().take(key, 2) for _ in range(4)]
    shared = "redis is down" not in request.node.name
    assert sum(turn.allowed for turn in turns) == (2 if shared else 4), "documented when down"
