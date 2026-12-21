"""Redis calls that must never hold up a request."""

import logging
import time
from asyncio import timeout
from collections.abc import Awaitable, Callable
from typing import Any

from redis.exceptions import RedisError

log = logging.getLogger(__name__)
Args = list[str | int | float]
PAUSE_SECONDS = 1.0  # after a failure, do not wait on Redis again for this long

# Every script takes the time as its first argument. 0 means Redis's own clock, so gateways
# whose clocks differ still agree. Tests pass a controlled time.
NOW = """
local now = tonumber(ARGV[1])
if now == 0 then
  local t = redis.call('TIME')
  now = tonumber(t[1]) * 1000 + math.floor(tonumber(t[2]) / 1000)
end
"""


class QuickRedis:
    def __init__(self, timeout_seconds: float, event: str) -> None:
        self._timeout = timeout_seconds
        self._event = event
        self._paused_until = 0.0
        self.answering = True  # what the last call saw

    async def run(self, call: Callable[[], Awaitable[Any]]) -> Any | None:
        """The result, or None when Redis cannot answer quickly."""
        if time.monotonic() < self._paused_until:
            return None
        try:
            async with timeout(self._timeout):
                result = await call()
            self.answering = True
            return result
        except (RedisError, OSError):  # TimeoutError is an OSError
            self.answering = False
            self._paused_until = time.monotonic() + PAUSE_SECONDS
            log.warning(self._event, exc_info=True)
            return None
