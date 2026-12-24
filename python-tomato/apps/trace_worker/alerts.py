"""Spend alerts: compare each team's settled spending with its thresholds, and post the
crossings to its webhook (docs/superpowers/specs/2026-12-24-spend-alerts-design.md).

Spending comes from `spend_accounts`, the ledger's running totals, never from traces. A
threshold is reached when settled spending is at least that share of the budget, or, for any
threshold, when the gateway has refused the team for its budget this month: the ledger refuses
once the worst case no longer fits, so spending can stop short of 100% (shared/alert_marks.py).

Each threshold fires at most once a month per team: the unique index refuses a second row, so
any number of workers can check at once. Delivery is at least once. A worker takes due alerts by
moving their next attempt a minute ahead (FOR UPDATE SKIP LOCKED), posts them outside any
transaction, then records the result. An alert that has not been delivered 24 hours after it
was made is given up.
"""

import asyncio
import json
import logging
import uuid
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any
from zoneinfo import ZoneInfo

from redis.asyncio import Redis
from redis.exceptions import RedisError
from sqlalchemy import and_, func, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncEngine

from shared import webhooks
from shared.alert_marks import was_refused
from shared.billing import Period
from shared.config import TraceWorkerSettings
from shared.models import SpendAccount, SpendAlert, SpendAlertSettings, Team

log = logging.getLogger(__name__)
RETRY_AFTER = (30, 120, 600, 1800)  # seconds, then hourly
HOURLY = 3600
GIVE_UP = timedelta(hours=24)
LEASE = timedelta(seconds=60)
# One attempt, the address check included, ends well inside its lease, so no other worker
# takes the alert while it is still being posted. A batch is posted at once, for the same reason.
ATTEMPT_LIMIT = 20.0
BATCH = 20
CENTS = Decimal("0.01")
Post = Callable[..., Awaitable[str]]


def _when(moment: datetime) -> str:
    return moment.astimezone(UTC).isoformat().replace("+00:00", "Z")


def body_of(alert: Any, team_name: str, sent_at: datetime) -> bytes:
    """The JSON a receiver gets. Names no request, model, key or text."""
    content: dict[str, Any] = {
        "type": "spend.test" if alert.test else "spend.threshold",
        "alert_id": str(alert.id),
        "team": {"id": str(alert.team_id), "name": team_name},
    }
    if not alert.test:
        content["threshold_percent"] = alert.threshold
    content |= {
        "spent_inr": str(alert.spent_inr.quantize(CENTS)),
        "budget_inr": str(alert.budget_inr.quantize(CENTS)),
        "month": f"{alert.period:%Y-%m}",
        "sent_at": _when(sent_at),
    }
    return json.dumps(content, separators=(",", ":")).encode()


class Alerts:
    def __init__(
        self,
        engine: AsyncEngine,
        redis: Redis,
        settings: TraceWorkerSettings,
        *,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
        post: Post = webhooks.post,
        resolve: webhooks.Resolver = webhooks.system_resolve,
    ) -> None:
        self._engine = engine
        self._redis = redis
        self._mode = settings.provider_mode.value
        self._zone = ZoneInfo(settings.billing_timezone)
        self._interval = settings.alert_check_seconds
        self._private = settings.private_webhooks_allowed
        self._clock = clock
        self._post = post
        self._resolve = resolve

    async def _refused(self, team_id: uuid.UUID, period: Period) -> bool:
        try:
            return await was_refused(self._redis, team_id, period.start)
        except (RedisError, OSError):
            log.warning("budget_refusal_read_failed", exc_info=True)
            return False

    async def check(self) -> int:
        """Records every threshold reached and not yet recorded this month. Returns how many."""
        period = Period.at(self._clock(), self._zone)
        spent = func.coalesce(SpendAccount.spent_inr, 0)
        query = (
            select(
                SpendAlertSettings.team_id,
                SpendAlertSettings.thresholds,
                Team.monthly_budget_inr,
                spent,
            )
            .join(Team, Team.id == SpendAlertSettings.team_id)
            .outerjoin(
                SpendAccount,
                and_(
                    SpendAccount.account_id == Team.id,
                    SpendAccount.provider_mode == self._mode,
                    SpendAccount.period == period.start,
                ),
            )
            .where(
                SpendAlertSettings.enabled.is_(True),
                SpendAlertSettings.webhook_url.is_not(None),
                func.cardinality(SpendAlertSettings.thresholds) > 0,
                Team.active.is_(True),
                Team.monthly_budget_inr > 0,
            )
        )
        async with self._engine.connect() as db:
            rows = (await db.execute(query)).all()
        reached = []
        for team_id, thresholds, budget, used in rows:
            refused = await self._refused(team_id, period)
            for threshold in thresholds:
                if refused or used * 100 >= budget * threshold:
                    reached.append(
                        {
                            "id": uuid.uuid4(),
                            "team_id": team_id,
                            "period": period.start,
                            "threshold": threshold,
                            "test": False,
                            "spent_inr": used,
                            "budget_inr": budget,
                            "created_at": self._clock(),
                            "next_attempt_at": self._clock(),
                        }
                    )
        if not reached:
            return 0
        statement = (
            insert(SpendAlert)
            .values(reached)
            .on_conflict_do_nothing(
                index_elements=["team_id", "period", "threshold"], index_where=~SpendAlert.test
            )
            .returning(SpendAlert.id)
        )
        async with self._engine.begin() as db:
            return len((await db.execute(statement)).all())

    async def _take(self) -> list[Any]:
        """Due alerts, leased to this worker for a minute."""
        now = self._clock()
        due = (
            select(SpendAlert.id)
            .where(SpendAlert.state == "pending", SpendAlert.next_attempt_at <= now)
            .order_by(SpendAlert.next_attempt_at)
            .limit(BATCH)
            .with_for_update(skip_locked=True)
            .scalar_subquery()
        )
        lease = (
            update(SpendAlert)
            .where(SpendAlert.id.in_(due))
            .values(next_attempt_at=now + LEASE)
            .returning(SpendAlert)
        )
        async with self._engine.begin() as db:
            taken = (await db.execute(lease)).all()
            if not taken:
                return []
            teams = {row.team_id for row in taken}
            settings = await db.execute(
                select(
                    SpendAlertSettings.team_id,
                    SpendAlertSettings.webhook_url,
                    SpendAlertSettings.signing_secret,
                    SpendAlertSettings.enabled,
                    Team.name,
                )
                .join(Team, Team.id == SpendAlertSettings.team_id)
                .where(SpendAlertSettings.team_id.in_(teams))
            )
            found = {row.team_id: row for row in settings}
        return [(row, found.get(row.team_id)) for row in taken]

    async def _attempt(self, alert: Any, setup: Any) -> str:
        if setup is None or not setup.enabled or not setup.webhook_url or not setup.signing_secret:
            return "switched off"
        try:
            address = await webhooks.check_address(
                setup.webhook_url, allow_private=self._private, resolve=self._resolve
            )
        except webhooks.RefusedAddress:
            return "refused address"
        now = self._clock()
        stamp = str(int(now.timestamp()))
        body = body_of(alert, setup.name, now)
        headers = {
            "X-Tomato-Alert-Id": str(alert.id),
            "X-Tomato-Timestamp": stamp,
            "X-Tomato-Signature": webhooks.sign(setup.signing_secret, stamp, body),
        }
        result: str = await self._post(address, body, headers)
        return result

    async def _record(self, alert: Any, result: str) -> None:
        now = self._clock()
        attempts = alert.attempts + 1
        values: dict[str, Any] = {"attempts": attempts, "last_result": result}
        if result.isdigit() and 200 <= int(result) < 300:
            values |= {"state": "delivered", "delivered_at": now}
        elif result == "switched off" or now - alert.created_at >= GIVE_UP:
            values |= {"state": "failed"}
        else:
            wait = RETRY_AFTER[attempts - 1] if attempts <= len(RETRY_AFTER) else HOURLY
            values |= {"next_attempt_at": now + timedelta(seconds=wait)}
        async with self._engine.begin() as db:
            await db.execute(update(SpendAlert).where(SpendAlert.id == alert.id).values(values))

    async def deliver(self) -> int:
        """Makes one attempt at every due alert. Returns how many."""
        taken = await self._take()
        await asyncio.gather(*(self._attempt_once(alert, setup) for alert, setup in taken))
        return len(taken)

    async def _attempt_once(self, alert: Any, setup: Any) -> None:
        try:
            async with asyncio.timeout(ATTEMPT_LIMIT):
                result = await self._attempt(alert, setup)
        except TimeoutError:
            result = "timeout"
        await self._record(alert, result)

    async def run_forever(self) -> None:
        while True:
            try:
                await self.check()
                while await self.deliver() == BATCH:
                    pass
            except (SQLAlchemyError, RedisError, OSError):
                log.warning("spend_alerts_failed", exc_info=True)
            await asyncio.sleep(self._interval)
