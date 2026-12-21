"""Requests per minute for each API key, over a rolling 60 seconds.

Counted in Redis, so all gateways share one count. If Redis cannot answer, each gateway counts for
itself until it can: limits become looser, never absent. Refused requests are not counted, so a
client that keeps trying still gets through as soon as there is room.
"""

import math
import time
import uuid
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass

from redis.asyncio import Redis

from apps.gateway.errors import GatewayError
from apps.gateway.quick_redis import NOW, Args, QuickRedis
from shared.config import GatewaySettings

WINDOW_MS = 60_000
MAX_LOCAL_KEYS = 10_000

# KEYS: requests. ARGV: now, window_ms, limit, unique member.
# Returns {1 if allowed, requests left, ms until one more would be allowed}.
_TAKE = (
    NOW
    + """
local window, limit = tonumber(ARGV[2]), tonumber(ARGV[3])
redis.call('ZREMRANGEBYSCORE', KEYS[1], '-inf', now - window)
local count = redis.call('ZCARD', KEYS[1])
if count < limit then
  redis.call('ZADD', KEYS[1], now, ARGV[4])
  redis.call('PEXPIRE', KEYS[1], window)
  return {1, limit - count - 1, 0}
end
if limit == 0 then return {0, 0, window} end
local blocking = redis.call('ZRANGE', KEYS[1], count - limit, count - limit, 'WITHSCORES')
return {0, 0, tonumber(blocking[2]) + window - now}
"""
)


@dataclass(frozen=True)
class Turn:
    allowed: bool
    limit: int
    remaining: int
    retry_after_ms: int
    shared: bool = True  # False if only this gateway counted, because Redis did not answer

    def headers(self) -> dict[str, str]:
        return {
            "x-ratelimit-limit-requests": str(self.limit),
            "x-ratelimit-remaining-requests": str(self.remaining),
        }

    def refusal(self) -> GatewayError:
        seconds = max(1, math.ceil(self.retry_after_ms / 1000))
        return GatewayError(
            429,
            "rate_limit_exceeded",
            f"This API key is limited to {self.limit} requests a minute. "
            f"Try again in {seconds} seconds.",
            type_="rate_limit_error",
            headers=self.headers() | {"Retry-After": str(seconds)},
        )


class RateLimiter:
    def __init__(
        self,
        redis: Redis,
        settings: GatewaySettings,
        *,
        clock_ms: Callable[[], int] | None = None,
        prefix: str = "tomato:rpm",
    ) -> None:
        self._clock_ms = clock_ms or (lambda: 0)
        self._local_ms = clock_ms or (lambda: int(time.monotonic() * 1000))
        self._prefix = prefix
        self._redis = QuickRedis(settings.health_timeout_seconds, "rate_limit_store_unavailable")
        self._take = redis.register_script(_TAKE)
        self._local: dict[uuid.UUID, deque[int]] = {}

    @property
    def shared(self) -> bool:
        return self._redis.answering

    async def take(self, key_id: uuid.UUID, limit: int) -> Turn:
        args: Args = [self._clock_ms(), WINDOW_MS, limit, uuid.uuid4().hex]
        key = f"{self._prefix}:{key_id}"
        result = await self._redis.run(lambda: self._take(keys=[key], args=args))
        if result is None:
            return self._take_locally(key_id, limit)
        return Turn(result[0] == 1, limit, int(result[1]), int(result[2]))

    def _take_locally(self, key_id: uuid.UUID, limit: int) -> Turn:
        now = self._local_ms()
        if len(self._local) >= MAX_LOCAL_KEYS:
            recent = {k: q for k, q in self._local.items() if q and q[-1] > now - WINDOW_MS}
            self._local = recent
        seen = self._local.setdefault(key_id, deque())
        while seen and seen[0] <= now - WINDOW_MS:
            seen.popleft()
        if len(seen) < limit:
            seen.append(now)
            return Turn(True, limit, limit - len(seen), 0, shared=False)
        wait = seen[len(seen) - limit] + WINDOW_MS - now if limit else WINDOW_MS
        return Turn(False, limit, 0, wait, shared=False)
