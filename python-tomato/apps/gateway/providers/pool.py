"""Provider connections, split into several small pools.

httpcore 1.0 walks every connection in a pool, and checks each idle one with a system call,
whenever a request starts or ends. That work grows with the square of the pool's size and runs
on the event loop. Measured with 50 streams starting at once: one pool of 50 connections spent
765 ms on it for 150 requests. Small pools keep the connections, and the reuse, without the cost.
"""

import itertools
from collections.abc import Sequence

import httpx

POOLS = 8
CONNECTIONS = 200  # in all, as before the split
KEPT_OPEN = 8  # idle connections kept for reuse, per pool


class SplitTransport(httpx.AsyncBaseTransport):
    """Sends each request through the next of several transports in turn."""

    def __init__(self, parts: Sequence[httpx.AsyncBaseTransport]) -> None:
        self.parts = list(parts)
        self._turns = itertools.cycle(self.parts)

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        return await next(self._turns).handle_async_request(request)

    async def aclose(self) -> None:
        for part in self.parts:
            await part.aclose()


def provider_transport() -> SplitTransport:
    limits = httpx.Limits(max_connections=CONNECTIONS // POOLS, max_keepalive_connections=KEPT_OPEN)
    return SplitTransport([httpx.AsyncHTTPTransport(limits=limits) for _ in range(POOLS)])
