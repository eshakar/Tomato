"""Monthly budgets, and the ledger of what every provider call cost.

Each call is an attempt with one life: reserved, then settled with the provider's own token counts,
or released if it was never billed. If nobody knows what it used, it becomes pending: the money
stays held, and after a wait the whole reservation is charged and labelled an estimate.

`usage_ledger` is the append-only history. `spend_accounts` holds its running totals, so a
reservation is one guarded update of one row. No lock is held while a model is generating.

The writing is done by two functions inside PostgreSQL, tomato_reserve and tomato_move (migration
0009), so that each step costs one round trip and holds its lock only that long.
"""

import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from enum import StrEnum
from zoneinfo import ZoneInfo

from sqlalchemy import and_, func, or_, select, text
from sqlalchemy.ext.asyncio import AsyncEngine

from shared.catalog import Rates
from shared.config import ProviderMode
from shared.models import SpendAccount, UsageAttempt, UsageEntry

# All evaluator teams together also draw on this one account.
EVALUATOR_POOL = uuid.UUID(int=0)
RECONCILE_BATCH = 500
ZERO = Decimal(0)


_RESERVE = text(
    "SELECT * FROM tomato_reserve(:id, :team, :key, :request, :attempt, :provider, :model, :mode, "
    ":period, :cost, :tokens, :rates, :at, :review_at, :pool, :pool_budget)"
)
_MOVE = text(
    "SELECT tomato_move(:id, :from, :state, :at, :pool, :reason, :review_at, :spend_inr, "
    ":spend_tokens, :input, :cached, :cache_write, :output, :reasoning)"
)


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
        # Each step is one call of a database function, which is a transaction by itself.
        self._direct = engine.execution_options(isolation_level="AUTOCOMMIT")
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
        cost = wanted.rates.ceiling_inr(wanted.input_tokens, wanted.output_tokens)
        tokens = wanted.input_tokens + wanted.output_tokens
        values = {
            "id": wanted.id,
            "team": wanted.team_id,
            "key": wanted.key_id,
            "request": wanted.request_id,
            "attempt": wanted.attempt,
            "provider": wanted.provider,
            "model": wanted.model,
            "mode": self._mode,
            "period": self.period().start,
            "cost": cost,
            "tokens": tokens,
            "rates": wanted.rates.model_dump_json(),
            "at": self.clock(),
            "review_at": wanted.review_at,
            "pool": EVALUATOR_POOL,
            "pool_budget": self._pool_budget,
        }
        async with self._direct.connect() as db:
            full = (await db.execute(_RESERVE, values)).one_or_none()
        if full is None:
            return
        if full.token_cap is not None and tokens > (left := full.token_cap - full.used_tokens):
            raise OverLimitError(
                Limit.TOKENS,
                cap=Decimal(full.token_cap),
                left=Decimal(max(left, 0)),
                needed=Decimal(tokens),
            )
        raise OverLimitError(
            Limit.EVALUATOR_BUDGET if full.full_account == EVALUATOR_POOL else Limit.BUDGET,
            cap=full.budget,
            left=max(full.budget - full.used_inr, ZERO),
            needed=cost,
        )

    async def settle(
        self, attempt_id: uuid.UUID, rates: Rates, usage: TokenUsage
    ) -> Decimal | None:
        """Replaces the hold with the real cost, at the prices it was reserved with.

        None if the attempt was already closed.
        """
        cost = rates.cost_inr(
            usage.input_tokens,
            usage.output_tokens,
            cached=usage.cached_input_tokens,
            cache_write=usage.cache_write_tokens,
        )
        spend = cost, usage.input_tokens + usage.output_tokens
        moved = await self._move(attempt_id, OPEN, State.SETTLED, spend=spend, usage=usage)
        return cost if moved else None

    async def release(self, attempt_id: uuid.UUID, reason: str) -> bool:
        """The provider did not bill this attempt."""
        return await self._move(attempt_id, OPEN, State.RELEASED, reason=reason)

    async def mark_pending(self, attempt_id: uuid.UUID, reason: str) -> bool:
        """The provider may have billed this attempt, but nobody knows how much. Keeps the hold."""
        review_at = self.clock() + self._pending
        reserved = (State.RESERVED.value,)
        return await self._move(
            attempt_id, reserved, State.PENDING, reason=reason, review_at=review_at
        )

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
                done[State.ESTIMATED.value] += await self._move(
                    row.id, (State.PENDING.value,), State.ESTIMATED, reason="no_usage"
                )
        return done

    async def _move(
        self,
        attempt_id: uuid.UUID,
        allowed: tuple[str, ...],
        state: State,
        *,
        spend: tuple[Decimal, int] | None = None,
        reason: str | None = None,
        review_at: datetime | None = None,
        usage: TokenUsage | None = None,
    ) -> bool:
        """Claims a change of state. Whoever comes second finds nothing to do and gets False."""
        inr, tokens = spend or (None, None)
        values = {
            "id": attempt_id,
            "from": list(allowed),
            "state": state.value,
            "at": self.clock(),
            "pool": EVALUATOR_POOL,
            "reason": reason,
            "review_at": review_at,
            "spend_inr": inr,
            "spend_tokens": tokens,
            "input": usage and usage.input_tokens,
            "cached": usage and usage.cached_input_tokens,
            "cache_write": usage and usage.cache_write_tokens,
            "output": usage and usage.output_tokens,
            "reasoning": usage and usage.reasoning_tokens,
        }
        async with self._direct.connect() as db:
            return bool(await db.scalar(_MOVE, values))

    async def totals(self, account: uuid.UUID) -> Totals:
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
            table.period == self.period().start,
        )
        async with self._engine.connect() as db:
            row = (await db.execute(query)).one_or_none()
        return Totals(**row._mapping) if row else Totals()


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
