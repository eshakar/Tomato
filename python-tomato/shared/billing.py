"""Monthly budgets, and the ledger of what every provider call cost.

Each call is an attempt with one life: reserved, then settled with the provider's own token counts,
or released if it was never billed. If nobody knows what it used, it becomes pending: the money
stays held, and after a wait the whole reservation is charged and labelled an estimate.

`usage_ledger` is the append-only history. `spend_accounts` holds its running totals, so a
reservation is one guarded update of one row. No lock is held while a model is generating.
"""

import uuid
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from enum import StrEnum
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy import and_, func, insert, or_, select, update
from sqlalchemy.dialects.postgresql import insert as upsert
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from shared.catalog import Rates
from shared.config import ProviderMode
from shared.models import SpendAccount, Team, UsageAttempt, UsageEntry
from shared.teams import TeamKind

# All evaluator teams together also draw on this one account.
EVALUATOR_POOL = uuid.UUID(int=0)
RECONCILE_BATCH = 500
ZERO = Decimal(0)


class State(StrEnum):
    """Also the names of ledger entries."""

    RESERVED = "reserved"
    PENDING = "pending"
    SETTLED = "settled"
    RELEASED = "released"
    ESTIMATED = "estimated"


OPEN = (State.RESERVED.value, State.PENDING.value)


class Limit(StrEnum):
    TOKENS = "tokens"
    BUDGET = "budget"
    EVALUATOR_BUDGET = "evaluator_budget"


class OverLimitError(Exception):
    def __init__(self, limit: Limit, *, cap: Decimal, left: Decimal, needed: Decimal) -> None:
        super().__init__(limit.value)
        self.limit = limit
        self.cap = cap
        self.left = left
        self.needed = needed


@dataclass(frozen=True)
class TokenUsage:
    """As the provider reported it. Cached and cache-write tokens are part of the input, and
    reasoning tokens are part of the output, so neither is ever added on top."""

    input_tokens: int
    output_tokens: int
    cached_input_tokens: int = 0
    cache_write_tokens: int = 0
    reasoning_tokens: int = 0


@dataclass(frozen=True)
class Reservation:
    team_id: uuid.UUID
    key_id: uuid.UUID
    request_id: str
    attempt: int
    provider: str
    model: str
    input_tokens: int
    output_tokens: int
    rates: Rates
    # When to assume the gateway died, if nobody has settled this attempt.
    review_at: datetime
    id: uuid.UUID


@dataclass(frozen=True)
class Period:
    """A calendar month in the billing time zone."""

    start: date
    resets_at: datetime

    @classmethod
    def at(cls, moment: datetime, zone: ZoneInfo) -> "Period":
        start = moment.astimezone(zone).date().replace(day=1)
        following = (start + timedelta(days=32)).replace(day=1)
        midnight = datetime(following.year, following.month, 1, tzinfo=zone)
        return cls(start, midnight.astimezone(UTC))


@dataclass(frozen=True)
class Totals:
    reserved_inr: Decimal = ZERO
    reserved_tokens: int = 0
    spent_inr: Decimal = ZERO
    spent_tokens: int = 0


class Ledger:
    def __init__(
        self,
        engine: AsyncEngine,
        *,
        mode: ProviderMode,
        zone: str,
        evaluator_budget_inr: Decimal,
        pending_seconds: float,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self._engine = engine
        # Fixture spending is imaginary, so it never uses up a real budget.
        self._mode = mode.value
        self._zone = ZoneInfo(zone)
        self._pool_budget = evaluator_budget_inr
        self._pending = timedelta(seconds=pending_seconds)
        self.clock = clock

    def period(self) -> Period:
        return Period.at(self.clock(), self._zone)

    async def reserve(self, wanted: Reservation) -> None:
        """Holds the most this attempt could cost, or raises OverLimitError and holds nothing."""
        period = self.period().start
        cost = wanted.rates.ceiling_inr(wanted.input_tokens, wanted.output_tokens)
        tokens = wanted.input_tokens + wanted.output_tokens
        async with self._engine.begin() as db:
            # Read here, not from the gateway's cache: a lowered budget applies at once.
            limits = Team.kind, Team.monthly_budget_inr, Team.monthly_token_cap
            team = (await db.execute(select(*limits).where(Team.id == wanted.team_id))).one()
            pooled = team.kind == TeamKind.EVALUATOR.value
            facts = {
                "team_id": wanted.team_id,
                "key_id": wanted.key_id,
                "request_id": wanted.request_id,
                "attempt": wanted.attempt,
                "provider": wanted.provider,
                "model": wanted.model,
                "provider_mode": self._mode,
                "period": period,
            }
            await db.execute(
                insert(UsageAttempt).values(
                    id=wanted.id,
                    state=State.RESERVED.value,
                    pooled=pooled,
                    reserved_inr=cost,
                    reserved_tokens=tokens,
                    rates=wanted.rates.model_dump(mode="json"),
                    created_at=self.clock(),
                    review_at=wanted.review_at,
                    **facts,
                )
            )
            await self._append(db, State.RESERVED, wanted.id, facts, hold=(cost, tokens))
            # Last, because each locks its row until the commit. Always the team, then the pool.
            await self._hold(
                db,
                wanted.team_id,
                period,
                cost,
                tokens,
                team.monthly_budget_inr,
                team.monthly_token_cap,
            )
            if pooled:
                await self._hold(db, EVALUATOR_POOL, period, cost, tokens, self._pool_budget, None)

    async def _hold(
        self,
        db: AsyncConnection,
        account: uuid.UUID,
        period: date,
        cost: Decimal,
        tokens: int,
        budget: Decimal,
        token_cap: int | None,
    ) -> None:
        table = SpendAccount
        fits_new = 0 < budget and cost <= budget and (token_cap is None or tokens <= token_cap)
        if fits_new:
            row = upsert(table).values(
                account_id=account,
                provider_mode=self._mode,
                period=period,
                reserved_inr=cost,
                reserved_tokens=tokens,
                spent_inr=0,
                spent_tokens=0,
            )
            room = [table.spent_inr + table.reserved_inr + cost <= budget]
            if token_cap is not None:
                room.append(table.spent_tokens + table.reserved_tokens + tokens <= token_cap)
            # PostgreSQL re-checks `room` after waiting for any other reservation on this row.
            held = await db.execute(
                row.on_conflict_do_update(
                    index_elements=[table.account_id, table.provider_mode, table.period],
                    set_={
                        "reserved_inr": table.reserved_inr + cost,
                        "reserved_tokens": table.reserved_tokens + tokens,
                    },
                    where=and_(*room),
                ).returning(table.account_id)
            )
            if held.first():
                return
        seen = await self._totals(db, account, period)
        tokens_left = None if token_cap is None else token_cap - seen.spent_tokens
        if tokens_left is not None:
            tokens_left -= seen.reserved_tokens
        if token_cap is not None and tokens_left is not None and tokens > tokens_left:
            raise OverLimitError(
                Limit.TOKENS,
                cap=Decimal(token_cap),
                left=Decimal(max(tokens_left, 0)),
                needed=Decimal(tokens),
            )
        raise OverLimitError(
            Limit.EVALUATOR_BUDGET if account == EVALUATOR_POOL else Limit.BUDGET,
            cap=budget,
            left=max(budget - seen.spent_inr - seen.reserved_inr, ZERO),
            needed=cost,
        )

    async def settle(self, attempt_id: uuid.UUID, usage: TokenUsage) -> Decimal | None:
        """Replaces the hold with the real cost. None if the attempt was already closed."""
        async with self._engine.begin() as db:
            attempt = await self._move(db, attempt_id, OPEN, State.SETTLED)
            if attempt is None:
                return None
            cost = Rates.model_validate(attempt.rates).cost_inr(
                usage.input_tokens,
                usage.output_tokens,
                cached=usage.cached_input_tokens,
                cache_write=usage.cache_write_tokens,
            )
            tokens = usage.input_tokens + usage.output_tokens
            await self._close(db, attempt, State.SETTLED, spend=(cost, tokens), usage=vars(usage))
            return cost

    async def release(self, attempt_id: uuid.UUID, reason: str) -> bool:
        """The provider did not bill this attempt."""
        async with self._engine.begin() as db:
            attempt = await self._move(db, attempt_id, OPEN, State.RELEASED)
            if attempt:
                await self._close(db, attempt, State.RELEASED, reason=reason)
            return attempt is not None

    async def mark_pending(self, attempt_id: uuid.UUID, reason: str) -> bool:
        """The provider may have billed this attempt, but nobody knows how much. Keeps the hold."""
        async with self._engine.begin() as db:
            attempt = await self._move(
                db, attempt_id, (State.RESERVED.value,), State.PENDING, self.clock() + self._pending
            )
            if attempt:
                facts = _facts(attempt)
                await self._append(db, State.PENDING, attempt.id, facts, reason=reason)
            return attempt is not None

    async def reconcile(self) -> dict[str, int]:
        """Moves on every attempt whose review time has passed. Safe to run in every gateway."""
        due = (
            select(UsageAttempt.id, UsageAttempt.state)
            .where(UsageAttempt.state.in_(OPEN), UsageAttempt.review_at <= self.clock())
            .where(UsageAttempt.provider_mode == self._mode)
            .order_by(UsageAttempt.review_at)
            .limit(RECONCILE_BATCH)
        )
        async with self._engine.connect() as db:
            rows = (await db.execute(due)).all()
        done = {State.PENDING.value: 0, State.ESTIMATED.value: 0}
        for row in rows:
            if row.state == State.RESERVED.value:
                moved = await self.mark_pending(row.id, "abandoned")
                done[State.PENDING.value] += moved
            else:
                done[State.ESTIMATED.value] += await self._estimate(row.id)
        return done

    async def _estimate(self, attempt_id: uuid.UUID) -> bool:
        async with self._engine.begin() as db:
            pending = (State.PENDING.value,)
            attempt = await self._move(db, attempt_id, pending, State.ESTIMATED)
            if attempt:
                spend = attempt.reserved_inr, attempt.reserved_tokens
                await self._close(db, attempt, State.ESTIMATED, spend=spend, reason="no_usage")
            return attempt is not None

    async def totals(self, account: uuid.UUID) -> Totals:
        async with self._engine.connect() as db:
            return await self._totals(db, account, self.period().start)

    async def _totals(self, db: AsyncConnection, account: uuid.UUID, period: date) -> Totals:
        table = SpendAccount
        columns = (
            table.reserved_inr,
            table.reserved_tokens,
            table.spent_inr,
            table.spent_tokens,
        )
        query = select(*columns).where(
            table.account_id == account,
            table.provider_mode == self._mode,
            table.period == period,
        )
        row = (await db.execute(query)).one_or_none()
        return Totals(**row._mapping) if row else Totals()

    async def _move(
        self,
        db: AsyncConnection,
        attempt_id: uuid.UUID,
        allowed: tuple[str, ...],
        state: State,
        review_at: datetime | None = None,
    ) -> Any | None:
        """Claims a change of state. Whoever comes second finds nothing to do."""
        values: dict[str, Any] = {"state": state.value}
        if review_at:
            values["review_at"] = review_at
        statement = (
            update(UsageAttempt)
            .where(UsageAttempt.id == attempt_id, UsageAttempt.state.in_(allowed))
            .values(**values)
            .returning(*UsageAttempt.__table__.columns)
        )
        return (await db.execute(statement)).one_or_none()

    async def _close(
        self,
        db: AsyncConnection,
        attempt: Any,
        state: State,
        *,
        spend: tuple[Decimal, int] = (ZERO, 0),
        reason: str | None = None,
        usage: Mapping[str, int] | None = None,
    ) -> None:
        hold = -attempt.reserved_inr, -attempt.reserved_tokens
        await self._append(
            db,
            state,
            attempt.id,
            _facts(attempt),
            hold=hold,
            spend=spend,
            reason=reason,
            usage=usage,
        )
        # The month it was reserved in, even if the answer arrived after midnight on the 1st.
        for account in (attempt.team_id, *([EVALUATOR_POOL] if attempt.pooled else [])):
            await db.execute(
                update(SpendAccount)
                .where(
                    SpendAccount.account_id == account,
                    SpendAccount.provider_mode == attempt.provider_mode,
                    SpendAccount.period == attempt.period,
                )
                .values(
                    reserved_inr=SpendAccount.reserved_inr + hold[0],
                    reserved_tokens=SpendAccount.reserved_tokens + hold[1],
                    spent_inr=SpendAccount.spent_inr + spend[0],
                    spent_tokens=SpendAccount.spent_tokens + spend[1],
                )
            )

    async def _append(
        self,
        db: AsyncConnection,
        entry: State,
        attempt_id: uuid.UUID,
        facts: Mapping[str, Any],
        *,
        hold: tuple[Decimal, int] = (ZERO, 0),
        spend: tuple[Decimal, int] = (ZERO, 0),
        reason: str | None = None,
        usage: Mapping[str, int] | None = None,
    ) -> None:
        await db.execute(
            insert(UsageEntry).values(
                at=self.clock(),
                entry=entry.value,
                attempt_id=attempt_id,
                hold_inr=hold[0],
                hold_tokens=hold[1],
                spend_inr=spend[0],
                spend_tokens=spend[1],
                reason=reason,
                **facts,
                **(usage or {}),
            )
        )


def _facts(attempt: Any) -> dict[str, Any]:
    names = (
        "team_id",
        "key_id",
        "request_id",
        "attempt",
        "provider",
        "model",
        "provider_mode",
        "period",
    )
    return {name: getattr(attempt, name) for name in names}


async def find_mismatches(engine: AsyncEngine) -> list[uuid.UUID]:
    """Team accounts whose running totals differ from the ledger. Should always be empty."""
    entry, account = UsageEntry, SpendAccount
    sums = (
        select(
            entry.team_id,
            entry.provider_mode,
            entry.period,
            func.sum(entry.hold_inr).label("reserved_inr"),
            func.sum(entry.hold_tokens).label("reserved_tokens"),
            func.sum(entry.spend_inr).label("spent_inr"),
            func.sum(entry.spend_tokens).label("spent_tokens"),
        )
        .group_by(entry.team_id, entry.provider_mode, entry.period)
        .subquery()
    )
    same_account = and_(
        account.account_id == sums.c.team_id,
        account.provider_mode == sums.c.provider_mode,
        account.period == sums.c.period,
    )
    names = ("reserved_inr", "reserved_tokens", "spent_inr", "spent_tokens")
    differs = or_(*(getattr(account, n).is_distinct_from(sums.c[n]) for n in names))
    query = (
        select(func.coalesce(account.account_id, sums.c.team_id))
        .select_from(account)
        .join(sums, same_account, full=True)
        .where(differs, account.account_id.is_distinct_from(EVALUATOR_POOL))
    )
    async with engine.connect() as db:
        return list((await db.scalars(query)).all())
