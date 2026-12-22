"""Budgets and the usage ledger, on a real PostgreSQL. Prices here are made up."""

import asyncio
import random
import uuid
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import insert, select, text, update
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

from shared.billing import (
    EVALUATOR_POOL,
    Ledger,
    Limit,
    OverLimitError,
    Period,
    Reservation,
    TokenUsage,
    Totals,
    find_mismatches,
)
from shared.catalog import ExchangeRate, LongContext, Price, Rates, load_catalog
from shared.config import ProviderMode
from shared.models import Team, UsageEntry
from shared.teams import TeamConfig, TeamKind

IST = ZoneInfo("Asia/Kolkata")
JAN = date(2026, 1, 1)
# 1 USD per million in, 4 out, and 100 INR to the dollar: one input token costs INR 0.0001.
RATES = Rates(
    pricing_version="test",
    price=Price(
        effective_from=JAN,
        input_usd_per_million=Decimal(1),
        output_usd_per_million=Decimal(4),
        cached_input_usd_per_million=Decimal("0.1"),
        cache_write_usd_per_million=Decimal("1.25"),
    ),
    long_context=None,
    exchange=ExchangeRate(effective_from=JAN, usd_inr=Decimal(100)),
)
PLAIN = Rates(
    pricing_version="test",
    price=Price(
        effective_from=JAN, input_usd_per_million=Decimal(1), output_usd_per_million=Decimal(4)
    ),
    long_context=None,
    exchange=RATES.exchange,
)
# With PLAIN, 6,000 in and 1,000 out cost exactly INR 1.
ONE_RUPEE = {"input_tokens": 6_000, "output_tokens": 1_000, "rates": PLAIN}


# Arithmetic


def test_months_start_at_midnight_in_the_billing_time_zone() -> None:
    def at(moment: str, zone: ZoneInfo = IST) -> Period:
        return Period.at(datetime.fromisoformat(moment), zone)

    january = datetime(2026, 12, 31, 18, 30, tzinfo=UTC)
    assert at("2026-12-31T18:29:59Z") == Period(date(2026, 12, 1), january)
    assert at("2026-12-31T18:30:00Z").start == date(2027, 1, 1)
    assert at("2027-01-31T20:00:00Z").start == date(2027, 2, 1)
    assert at("2028-02-29T12:00:00Z").resets_at == datetime(2028, 2, 29, 18, 30, tzinfo=UTC)
    # Clocks change on 8 March 2026 in New York, so the month ends at 04:00, not 05:00, UTC.
    new_york = at("2026-03-01T12:00:00Z", ZoneInfo("America/New_York"))
    assert new_york.resets_at == datetime(2026, 4, 1, 4, tzinfo=UTC)


def test_every_token_is_priced_once() -> None:
    assert RATES.cost_inr(1_000_000, 0) == 100
    assert RATES.cost_inr(0, 1_000_000) == 400
    # 1,000 in: 600 cached, 300 written to the cache, 100 plain. In INR: 0.006 + 0.0375 + 0.01.
    assert RATES.cost_inr(1_000, 0, cached=600, cache_write=300) == Decimal("0.0535")
    assert RATES.cost_inr(100, 0, cached=500, cache_write=500) == Decimal("0.001"), "never over 100"
    assert PLAIN.cost_inr(1_000, 0, cached=600, cache_write=300) == Decimal("0.1"), "no discount"
    assert RATES.ceiling_inr(1_000, 0) == Decimal("0.125"), "as if all of it were written"


def test_long_prompts_raise_every_price() -> None:
    long = LongContext(
        above_input_tokens=1_000, input_multiplier=Decimal(2), output_multiplier=Decimal("1.5")
    )
    rates = RATES.model_copy(update={"long_context": long})
    assert rates.cost_inr(1_000, 1_000) == Decimal("0.5")
    assert rates.cost_inr(1_001, 1_000, cached=1_001) == Decimal("0.02002") + Decimal("0.6")


def test_the_real_catalogue_uses_dated_prices() -> None:
    catalog = load_catalog()
    flash = catalog.find("gemini-3.8-flash")
    assert flash
    december = catalog.rates(flash, date(2026, 12, 31))
    january = catalog.rates(flash, date(2027, 1, 1))
    assert january.cost_inr(1_000, 500, cached=200) == 2 * december.cost_inr(1_000, 500, cached=200)
    for model in catalog.models:
        price = catalog.rates(model, date(2026, 12, 21)).price
        assert price.cached_input_usd_per_million is not None
        assert price.cached_input_usd_per_million < price.input_usd_per_million


# The ledger


@dataclass
class Books:
    engine: AsyncEngine
    now: datetime = datetime(2026, 12, 21, 6, tzinfo=UTC)
    ledgers: dict[ProviderMode, Ledger] = field(default_factory=dict)

    def ledger(self, mode: ProviderMode = ProviderMode.REAL, pool: int = 1_000_000) -> Ledger:
        return Ledger(
            self.engine,
            mode=mode,
            zone="Asia/Kolkata",
            evaluator_budget_inr=Decimal(pool),
            pending_seconds=900,
            clock=lambda: self.now,
        )

    async def team(
        self, budget: object = 100, tokens: int | None = None, kind: TeamKind = TeamKind.STANDARD
    ) -> uuid.UUID:
        config = TeamConfig(monthly_budget_inr=Decimal(str(budget)), monthly_token_cap=tokens)
        team_id = uuid.uuid4()
        expires = self.now + timedelta(days=1) if kind is TeamKind.EVALUATOR else None
        values = {"id": team_id, "name": "t", "kind": kind.value, "expires_at": expires}
        async with self.engine.begin() as db:
            await db.execute(insert(Team).values(**values, **config.model_dump()))
        return team_id

    async def rows(self, team: uuid.UUID) -> list[Any]:
        table = UsageEntry.__table__
        query = select(table).where(table.c.team_id == team).order_by(table.c.id)
        async with self.engine.connect() as db:
            return list((await db.execute(query)).all())


def wanted(books: Books, team: uuid.UUID, **changes: Any) -> Reservation:
    values: dict[str, Any] = {
        "id": uuid.uuid4(),
        "team_id": team,
        "key_id": uuid.uuid4(),
        "request_id": "req_test",
        "attempt": 1,
        "provider": "openai",
        "model": "m",
        "review_at": books.now + timedelta(seconds=360),
        **ONE_RUPEE,
    }
    return Reservation(**(values | changes))


async def try_reserve(ledger: Ledger, reservation: Reservation) -> OverLimitError | None:
    try:
        await ledger.reserve(reservation)
    except OverLimitError as error:
        return error
    return None


@pytest.fixture
async def books(migrated_database: str) -> AsyncIterator[Books]:
    engine = create_async_engine(migrated_database)
    books = Books(engine)
    yield books
    assert await find_mismatches(engine) == [], "totals must always equal the ledger"
    await engine.dispose()


async def test_worked_example(books: Books) -> None:
    """The example in docs/architecture.md. A failed call, a fallback, then a lost stream."""
    ledger, team = books.ledger(), await books.team(budget=10)
    failed, answered, lost = (
        wanted(books, team, attempt=n, rates=RATES, input_tokens=2_000, output_tokens=1_000)
        for n in (1, 2, 3)
    )
    # Each holds 2,000 x 1.25 + 1,000 x 4 = USD 0.0065, or INR 0.65.
    await ledger.reserve(failed)
    await ledger.release(failed.id, "unavailable")
    await ledger.reserve(answered)
    usage = TokenUsage(
        input_tokens=1_200, output_tokens=300, cached_input_tokens=1_000, reasoning_tokens=120
    )
    # 200 x 1 + 1,000 x 0.1 + 300 x 4 = USD 0.0015. Reasoning is already in the 300.
    assert await ledger.settle(answered.id, answered.rates, usage) == Decimal("0.15")
    await ledger.reserve(lost)
    await ledger.mark_pending(lost.id, "stream_closed")
    assert await ledger.totals(team) == Totals(Decimal("0.65"), 3_000, Decimal("0.15"), 1_500)
    books.now += timedelta(seconds=900)
    await ledger.reconcile()

    rows = [(r.attempt, r.entry, r.hold_inr, r.spend_inr) for r in await books.rows(team)]
    held, spent, none = Decimal("0.65"), Decimal("0.15"), Decimal(0)
    assert rows == [
        (1, "reserved", held, none),
        (1, "released", -held, none),
        (2, "reserved", held, none),
        (2, "settled", -held, spent),
        (3, "reserved", held, none),
        (3, "pending", none, none),
        (3, "estimated", -held, held),
    ]
    settled, estimated = (await books.rows(team))[3], (await books.rows(team))[6]
    assert (settled.input_tokens, settled.cached_input_tokens, settled.output_tokens) == (
        1_200,
        1_000,
        300,
    )
    assert estimated.input_tokens is None, "an estimate never looks like a provider's count"
    assert await ledger.totals(team) == Totals(none, 0, Decimal("0.80"), 4_500)


async def test_the_last_rupee_is_sold_once(books: Books) -> None:
    team = await books.team(budget=3)
    # Two gateways and many keys, all at the same moment.
    ledgers = [books.ledger(), books.ledger()]
    results = await asyncio.gather(
        *(try_reserve(ledgers[i % 2], wanted(books, team)) for i in range(40))
    )
    refused = [error for error in results if error]
    assert len(refused) == 37
    assert all(error.limit is Limit.BUDGET and error.left == 0 for error in refused)
    assert await ledgers[0].totals(team) == Totals(Decimal(3), 21_000)
    assert len(await books.rows(team)) == 3, "a refused reservation leaves nothing behind"


async def test_settling_gives_back_what_was_not_used(books: Books) -> None:
    ledger, team = books.ledger(), await books.team(budget=1)
    first = wanted(books, team)
    await ledger.reserve(first)
    assert await try_reserve(ledger, wanted(books, team))
    await ledger.settle(first.id, first.rates, TokenUsage(input_tokens=1, output_tokens=0))
    small = wanted(books, team, input_tokens=5_999)
    assert await try_reserve(ledger, small) is None, "exactly the rest of the budget"


async def test_token_cap(books: Books) -> None:
    ledger, team = books.ledger(), await books.team(budget=1_000, tokens=10_000)
    assert await try_reserve(ledger, wanted(books, team)) is None
    error = await try_reserve(ledger, wanted(books, team))
    assert error and error.limit is Limit.TOKENS
    assert (int(error.left), int(error.needed)) == (3_000, 7_000)
    too_big = await try_reserve(ledger, wanted(books, await books.team(tokens=6_999)))
    assert too_big and too_big.limit is Limit.TOKENS


@pytest.mark.parametrize(("budget", "tokens"), [(0, None), (100, 0)])
async def test_zero_means_nothing_is_allowed(books: Books, budget: int, tokens: int | None) -> None:
    ledger, team = books.ledger(), await books.team(budget, tokens)
    assert await try_reserve(ledger, wanted(books, team))
    if budget == 0:
        free = RATES.price.model_copy(
            update={
                "input_usd_per_million": Decimal(0),
                "output_usd_per_million": Decimal(0),
                "cache_write_usd_per_million": None,
            }
        )
        rates = PLAIN.model_copy(update={"price": free})
        assert await try_reserve(ledger, wanted(books, team, rates=rates)), "even a free model"


async def test_an_attempt_is_closed_once(books: Books) -> None:
    ledger, team = books.ledger(), await books.team()
    attempt = wanted(books, team)
    await ledger.reserve(attempt)
    usage = TokenUsage(input_tokens=100, output_tokens=10)
    await asyncio.gather(
        *(ledger.settle(attempt.id, attempt.rates, usage) for _ in range(5)),
        *(ledger.release(attempt.id, "x") for _ in range(5)),
        *(ledger.mark_pending(attempt.id, "x") for _ in range(5)),
    )
    closing = [r.entry for r in await books.rows(team) if r.entry in ("settled", "released")]
    assert len(closing) == 1
    assert (await ledger.totals(team)).reserved_inr == 0
    assert await ledger.settle(uuid.uuid4(), PLAIN, usage) is None, (
        "an unknown attempt changes nothing"
    )


async def test_usage_that_arrives_late_still_counts(books: Books) -> None:
    ledger, team = books.ledger(), await books.team()
    attempt = wanted(books, team)
    await ledger.reserve(attempt)
    await ledger.mark_pending(attempt.id, "timeout")
    await ledger.settle(attempt.id, attempt.rates, TokenUsage(input_tokens=1_000, output_tokens=0))
    assert (await ledger.totals(team)).spent_inr == Decimal("0.1")
    books.now += timedelta(days=1)
    assert await ledger.reconcile() == {"pending": 0, "estimated": 0}


async def test_a_gateway_that_dies_leaves_a_hold_that_is_resolved(books: Books) -> None:
    ledger, team = books.ledger(), await books.team()
    await ledger.reserve(wanted(books, team))
    books.now += timedelta(seconds=359)
    assert await ledger.reconcile() == {"pending": 0, "estimated": 0}, "it may still be running"
    books.now += timedelta(seconds=1)
    both = await asyncio.gather(ledger.reconcile(), books.ledger().reconcile())
    assert sum(done["pending"] for done in both) == 1, "two gateways do the work once"
    books.now += timedelta(seconds=900)
    assert (await ledger.reconcile())["estimated"] == 1
    assert [row.reason for row in await books.rows(team)] == [None, "abandoned", "no_usage"]
    assert await ledger.totals(team) == Totals(Decimal(0), 0, Decimal(1), 7_000)


async def test_a_new_month_starts_fresh_and_old_calls_stay_in_theirs(books: Books) -> None:
    books.now = datetime(2026, 12, 31, 18, 29, 59, tzinfo=UTC)
    ledger, team = books.ledger(), await books.team(budget=1)
    december = wanted(books, team)
    await ledger.reserve(december)
    assert await try_reserve(ledger, wanted(books, team))
    books.now += timedelta(seconds=1)
    assert await try_reserve(ledger, wanted(books, team)) is None, "January has its own budget"
    await ledger.settle(
        december.id, december.rates, TokenUsage(input_tokens=6_000, output_tokens=1_000)
    )
    assert await ledger.totals(team) == Totals(Decimal(1), 7_000), "January is untouched"
    assert (await books.rows(team))[-1].period == date(2026, 12, 1)


async def test_evaluator_teams_share_one_more_budget(books: Books) -> None:
    ledger = books.ledger(pool=2)
    teams = [await books.team(budget=100, kind=TeamKind.EVALUATOR) for _ in range(3)]
    results = await asyncio.gather(*(try_reserve(ledger, wanted(books, t)) for t in teams * 4))
    assert sum(error is None for error in results) == 2
    assert {error.limit for error in results if error} == {Limit.EVALUATOR_BUDGET}
    assert (await ledger.totals(EVALUATOR_POOL)).reserved_inr == 2
    held = [(await ledger.totals(team)).reserved_inr for team in teams]
    assert sum(held) == 2, "a refusal by the pool also undoes the team's own hold"
    assert await try_reserve(ledger, wanted(books, await books.team())) is None, (
        "others are not in it"
    )


async def test_fixture_spending_never_uses_real_budget(books: Books) -> None:
    team = await books.team(budget=1)
    assert await try_reserve(books.ledger(ProviderMode.FIXTURE), wanted(books, team)) is None
    assert await try_reserve(books.ledger(), wanted(books, team)) is None


async def test_a_lowered_budget_applies_to_the_next_call(books: Books) -> None:
    ledger, team = books.ledger(), await books.team(budget=100)
    await ledger.reserve(wanted(books, team))
    async with books.engine.begin() as db:
        await db.execute(update(Team).where(Team.id == team).values(monthly_budget_inr=Decimal(1)))
    error = await try_reserve(ledger, wanted(books, team))
    assert error and error.left == 0


async def test_the_ledger_cannot_be_rewritten(books: Books) -> None:
    await books.ledger().reserve(wanted(books, await books.team()))
    for change in ("UPDATE usage_ledger SET spend_inr = 0", "DELETE FROM usage_ledger"):
        with pytest.raises(DBAPIError, match="append-only"):
            async with books.engine.begin() as db:
                await db.execute(text(change))


async def test_totals_survive_a_storm(books: Books) -> None:
    """Random outcomes from many callers at once. The fixture then compares totals and ledger."""
    chance = random.Random(5)  # noqa: S311
    ledger, teams = books.ledger(), [await books.team(budget=20) for _ in range(3)]

    async def call(team: uuid.UUID, outcome: int, tokens: int) -> None:
        attempt = wanted(books, team)
        if await try_reserve(ledger, attempt):
            return
        if outcome == 0:
            await ledger.release(attempt.id, "x")
        elif outcome == 1:
            await ledger.mark_pending(attempt.id, "x")
        else:
            await ledger.settle(
                attempt.id, attempt.rates, TokenUsage(input_tokens=tokens, output_tokens=tokens)
            )

    plans = [(chance.choice(teams), chance.randrange(4), chance.randrange(900)) for _ in range(150)]
    await asyncio.gather(*(call(*plan) for plan in plans))
    for team in teams:
        seen = await ledger.totals(team)
        assert 0 < seen.spent_inr + seen.reserved_inr <= 20
