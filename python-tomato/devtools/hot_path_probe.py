"""Stopwatches around the gateway's shared resources, for devtools.hot_path_lab only.

devtools.load_gateway installs them when TOMATO_LOAD_PROBE is set; apps/gateway knows nothing of
them. Each one records wall-clock milliseconds in this process:

- lane_wait: waiting for the team's share of database connections, before a ledger step.
- pool_wait: taking a connection from SQLAlchemy's pool, opening one if needed.
- ledger_reserve, ledger_close: the ledger steps themselves, pool wait included.
- encoder: one question through the sentence encoder, its queue for the threads included.
"""

import time
from collections import defaultdict
from collections.abc import Awaitable, Callable
from functools import wraps
from types import TracebackType
from typing import Any

from devtools.load_lab import percentile

samples: defaultdict[str, list[float]] = defaultdict(list)


def _timed[**P, T](name: str, call: Callable[P, Awaitable[T]]) -> Callable[P, Awaitable[T]]:
    @wraps(call)
    async def timed(*args: P.args, **kwargs: P.kwargs) -> T:
        began = time.perf_counter()
        try:
            return await call(*args, **kwargs)
        finally:
            samples[name].append((time.perf_counter() - began) * 1000)

    return timed


class _TimedLane:
    def __init__(self, lane: Any) -> None:
        self._lane = lane

    async def __aenter__(self) -> None:
        began = time.perf_counter()
        await self._lane.acquire()
        samples["lane_wait"].append((time.perf_counter() - began) * 1000)

    async def __aexit__(
        self,
        kind: type[BaseException] | None,
        error: BaseException | None,
        trace: TracebackType | None,
    ) -> None:
        self._lane.release()


def install() -> None:
    from sqlalchemy.pool import AsyncAdaptedQueuePool

    from apps.gateway.encoder import EncoderPool
    from apps.gateway.metering import Billing
    from shared.billing import Ledger

    # setattr, because replacing methods at run time is beyond what the types describe.
    lane = Billing.lane
    setattr(Billing, "lane", lambda self, team: _TimedLane(lane(self, team)))  # noqa: B010
    setattr(Ledger, "reserve", _timed("ledger_reserve", Ledger.reserve))  # noqa: B010
    for step in ("settle", "release", "mark_pending"):
        setattr(Ledger, step, _timed("ledger_close", getattr(Ledger, step)))
    setattr(EncoderPool, "encode", _timed("encoder", EncoderPool.encode))  # noqa: B010

    take = AsyncAdaptedQueuePool._do_get

    def timed_take(self: AsyncAdaptedQueuePool) -> Any:
        began = time.perf_counter()
        try:
            return take(self)
        finally:
            samples["pool_wait"].append((time.perf_counter() - began) * 1000)

    setattr(AsyncAdaptedQueuePool, "_do_get", timed_take)  # noqa: B010


def summary() -> dict[str, dict[str, float]]:
    """Per stopwatch: count, p50, p95, p99 and max in milliseconds. Forgets what it reports."""
    found = {name: values for name, values in samples.items() if values}
    samples.clear()
    return {
        name: {
            "count": len(values),
            "p50": round(percentile(values, 50), 2),
            "p95": round(percentile(values, 95), 2),
            "p99": round(percentile(values, 99), 2),
            "max": round(max(values), 2),
        }
        for name, values in found.items()
    }
