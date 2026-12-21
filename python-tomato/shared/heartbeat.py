"""Each process publishes its own readiness to Redis; the control API reads them back.

Keys expire, so a crashed or hung process disappears without anyone cleaning up. With several
replicas of one service the last writer wins: this reports "at least one instance", not a count.
"""

import asyncio
import logging
from datetime import UTC, datetime

from redis.asyncio import Redis

from shared.contracts import CheckState, Heartbeat, ServiceName, ServiceStatus
from shared.dependencies import Dependencies

log = logging.getLogger(__name__)
MISSED_BEATS = 3


def heartbeat_key(service: ServiceName) -> str:
    return f"tomato:heartbeat:{service.value}"


async def publish_heartbeats(service: ServiceName, deps: Dependencies, interval: float) -> None:
    ttl_ms = int(interval * MISSED_BEATS * 1000)
    while True:
        try:
            checks = await deps.check()
            beat = Heartbeat(
                service=service,
                ready=all(c.state is CheckState.OK for c in checks),
                sent_at=datetime.now(UTC),
            )
            await deps.redis.set(heartbeat_key(service), beat.model_dump_json(), px=ttl_ms)
        except Exception:
            log.warning("heartbeat_failed", exc_info=True)
        await asyncio.sleep(interval)


async def read_service_statuses(redis: Redis) -> list[ServiceStatus]:
    names = list(ServiceName)
    values = await redis.mget([heartbeat_key(n) for n in names])
    return [_status(name, raw) for name, raw in zip(names, values, strict=True)]


def _status(name: ServiceName, raw: bytes | str | None) -> ServiceStatus:
    if raw is None:
        return ServiceStatus(name=name, state=CheckState.FAILED, detail="No recent heartbeat")
    if not Heartbeat.model_validate_json(raw).ready:
        return ServiceStatus(name=name, state=CheckState.FAILED, detail="Running, not ready")
    return ServiceStatus(name=name, state=CheckState.OK, detail="Process ready")
