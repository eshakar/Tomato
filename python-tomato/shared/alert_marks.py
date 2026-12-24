"""The mark the gateway leaves when it refuses a team for its monthly budget.

The ledger refuses a request once its worst-case cost no longer fits, so settled spending can
stop short of the budget and never reach 100%. The spend alert check (apps/trace_worker/alerts.py)
reads this mark as reaching 100%. Only a refusal writes it, never a normal request.
"""

import logging
import uuid
from datetime import date, timedelta

from redis.asyncio import Redis
from redis.exceptions import RedisError

log = logging.getLogger(__name__)
KEEP = timedelta(days=40)  # past the end of any month


def refused_key(team_id: uuid.UUID, period: date) -> str:
    return f"tomato:budget_refused:{team_id}:{period:%Y-%m}"


async def mark_refused(redis: Redis, team_id: uuid.UUID, period: date) -> None:
    try:
        await redis.set(refused_key(team_id, period), "1", ex=KEEP)
    except (RedisError, OSError):
        log.warning("budget_refusal_mark_failed", exc_info=True)


async def was_refused(redis: Redis, team_id: uuid.UUID, period: date) -> bool:
    return bool(await redis.exists(refused_key(team_id, period)))
