"""Health of each provider model, shared by every gateway through Redis.

A circuit breaker per model: enough transient failures in a short window open it, and while it is
open nobody calls that model. After a pause one request, holding a lease, tries it. Success closes
the breaker and failure opens it again. Also keeps recent times to first token.

If Redis is unavailable every model counts as healthy: losing this must not stop requests.
"""

import logging
import statistics
import time
import uuid
from asyncio import timeout
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

from redis.asyncio import Redis
from redis.exceptions import RedisError

from shared.catalog import ModelSpec
from shared.config import GatewaySettings

log = logging.getLogger(__name__)
TTFT_WINDOW_MS = 10 * 60 * 1000
TTFT_MAX_SAMPLES = 50
TTFT_MIN_SAMPLES = 5  # below this the catalogue's cold-start value is used
Args = list[str | int | float]
REDIS_PAUSE_SECONDS = 1.0  # after a Redis failure, do not wait on it again for this long

# Every script takes the time as its first argument. 0 means Redis's own clock, so gateways
# whose clocks differ still agree. Tests pass a controlled time.
_NOW = """
local now = tonumber(ARGV[1])
if now == 0 then
  local t = redis.call('TIME')
  now = tonumber(t[1]) * 1000 + math.floor(tonumber(t[2]) / 1000)
end
"""

# KEYS: state. ARGV: now, open_ms, lease_ms, token. Returns {verdict, ms until worth retrying}.
_ACQUIRE = (
    _NOW
    + """
local opened = tonumber(redis.call('HGET', KEYS[1], 'opened_at'))
if not opened then return {'closed', 0} end
local wait = opened + tonumber(ARGV[2]) - now
if wait > 0 then return {'open', wait} end
local leased = tonumber(redis.call('HGET', KEYS[1], 'probe_until') or '0')
if leased > now then return {'open', leased - now} end
redis.call('HSET', KEYS[1], 'probe', ARGV[4], 'probe_until', now + tonumber(ARGV[3]))
return {'probe', 0}
"""
)

# KEYS: state, failures. ARGV: now, window_ms, threshold, open_ms, token, unique member.
# A late failure from a request sent before the breaker opened changes nothing.
_FAILURE = (
    _NOW
    + """
if redis.call('HEXISTS', KEYS[1], 'opened_at') == 1 then
  if ARGV[5] == '' or redis.call('HGET', KEYS[1], 'probe') ~= ARGV[5] then return 'ignored' end
else
  redis.call('ZREMRANGEBYSCORE', KEYS[2], '-inf', now - tonumber(ARGV[2]))
  redis.call('ZADD', KEYS[2], now, ARGV[6])
  redis.call('PEXPIRE', KEYS[2], tonumber(ARGV[2]) * 2)
  if redis.call('ZCARD', KEYS[2]) < tonumber(ARGV[3]) then return 'counted' end
end
redis.call('DEL', KEYS[1], KEYS[2])
redis.call('HSET', KEYS[1], 'opened_at', now)
redis.call('PEXPIRE', KEYS[1], tonumber(ARGV[4]) + 3600000)
return 'opened'
"""
)

# KEYS: state. ARGV: token, 1 to close or 0 to only give the lease back.
_SETTLE = """
if redis.call('HGET', KEYS[1], 'probe') ~= ARGV[1] then return 'ignored' end
if ARGV[2] == '1' then redis.call('DEL', KEYS[1]) return 'closed' end
redis.call('HDEL', KEYS[1], 'probe', 'probe_until')
return 'released'
"""

# KEYS: samples. ARGV: now, window_ms, max samples, unique id, milliseconds.
_RECORD_TTFT = (
    _NOW
    + """
redis.call('ZADD', KEYS[1], now, ARGV[4] .. ':' .. ARGV[5])
redis.call('ZREMRANGEBYSCORE', KEYS[1], '-inf', now - tonumber(ARGV[2]))
redis.call('ZREMRANGEBYRANK', KEYS[1], 0, -tonumber(ARGV[3]) - 1)
redis.call('PEXPIRE', KEYS[1], tonumber(ARGV[2]))
return 1
"""
)

# KEYS: samples for each model. ARGV: now, window_ms.
_READ_TTFT = (
    _NOW
    + """
local found = {}
for i, key in ipairs(KEYS) do
  found[i] = redis.call('ZRANGEBYSCORE', key, '(' .. (now - tonumber(ARGV[2])), '+inf')
end
return found
"""
)


@dataclass(frozen=True)
class Permit:
    allowed: bool
    # Set only for the one request testing a model whose breaker is open.
    probe: str | None = None
    retry_after: float | None = None


class ProviderHealth:
    def __init__(
        self,
        redis: Redis,
        settings: GatewaySettings,
        *,
        clock_ms: Callable[[], int] | None = None,
        prefix: str = "tomato:health",
    ) -> None:
        self._clock_ms = clock_ms or (lambda: 0)
        # Fixture results must never influence real routing on a shared Redis.
        self._prefix = f"{prefix}:{settings.provider_mode.value}"
        self._timeout = settings.health_timeout_seconds
        self._threshold = settings.breaker_failure_threshold
        self._window_ms = int(settings.breaker_window_seconds * 1000)
        self._open_ms = int(settings.breaker_open_seconds * 1000)
        # Outlives any single attempt. If a gateway dies mid-probe, another probe follows.
        self._lease_ms = int((settings.provider_response_timeout_seconds + 10) * 1000)
        self._paused_until = 0.0
        self._acquire = redis.register_script(_ACQUIRE)
        self._failure = redis.register_script(_FAILURE)
        self._settle = redis.register_script(_SETTLE)
        self._record_ttft = redis.register_script(_RECORD_TTFT)
        self._read_ttft = redis.register_script(_READ_TTFT)

    def _key(self, kind: str, model: ModelSpec) -> str:
        return f"{self._prefix}:{kind}:{model.provider.value}:{model.id}"

    async def _run(self, call: Callable[[], Awaitable[Any]]) -> Any | None:
        """The script's result, or None when Redis cannot answer quickly."""
        if time.monotonic() < self._paused_until:
            return None
        try:
            async with timeout(self._timeout):
                return await call()
        except (RedisError, OSError):  # TimeoutError is an OSError
            self._paused_until = time.monotonic() + REDIS_PAUSE_SECONDS
            log.warning("provider_health_unavailable", exc_info=True)
            return None

    async def acquire(self, model: ModelSpec) -> Permit:
        """Ask before every call. A permit with a probe must be settled by one of the below."""
        token = uuid.uuid4().hex
        args: Args = [self._clock_ms(), self._open_ms, self._lease_ms, token]
        result = await self._run(
            lambda: self._acquire(keys=[self._key("breaker", model)], args=args)
        )
        if result is None or result[0] == "closed":
            return Permit(allowed=True)
        if result[0] == "probe":
            log.info("breaker_probe model=%s", model.id)
            return Permit(allowed=True, probe=token)
        return Permit(allowed=False, retry_after=int(result[1]) / 1000)

    async def failed(self, model: ModelSpec, permit: Permit) -> None:
        """A transient provider failure. Never for client mistakes or injected chaos."""
        keys = [self._key("breaker", model), self._key("failures", model)]
        args: Args = [
            self._clock_ms(),
            self._window_ms,
            self._threshold,
            self._open_ms,
            permit.probe or "",
            uuid.uuid4().hex,
        ]
        if await self._run(lambda: self._failure(keys=keys, args=args)) == "opened":
            log.warning("breaker_opened provider=%s model=%s", model.provider.value, model.id)

    async def succeeded(self, model: ModelSpec, permit: Permit) -> None:
        if permit.probe and await self._settle_probe(model, permit.probe, close=True) == "closed":
            log.info("breaker_closed provider=%s model=%s", model.provider.value, model.id)

    async def released(self, model: ModelSpec, permit: Permit) -> None:
        """The call ended without saying anything about the provider, so let someone else probe."""
        if permit.probe:
            await self._settle_probe(model, permit.probe, close=False)

    async def _settle_probe(self, model: ModelSpec, token: str, *, close: bool) -> Any | None:
        args: Args = [token, int(close)]
        return await self._run(lambda: self._settle(keys=[self._key("breaker", model)], args=args))

    async def record_first_token(self, model: ModelSpec, milliseconds: float) -> None:
        args: Args = [
            self._clock_ms(),
            TTFT_WINDOW_MS,
            TTFT_MAX_SAMPLES,
            uuid.uuid4().hex,
            round(milliseconds),
        ]
        await self._run(lambda: self._record_ttft(keys=[self._key("ttft", model)], args=args))

    async def first_token_ms(self, models: list[ModelSpec]) -> dict[str, float]:
        """Median of recent streams, for the models that have enough of them."""
        args: Args = [self._clock_ms(), TTFT_WINDOW_MS]
        keys = [self._key("ttft", model) for model in models]
        rows = await self._run(lambda: self._read_ttft(keys=keys, args=args)) if keys else None
        return {
            model.id: statistics.median(int(sample.rsplit(":", 1)[1]) for sample in samples)
            for model, samples in zip(models, rows or [[]] * len(models), strict=True)
            if len(samples) >= TTFT_MIN_SAMPLES
        }
