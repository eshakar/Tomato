"""Traces and the figures made from them. Mounted under /api/admin, so it needs the admin token.

Only traces from this deployment's provider mode are counted, so fixture results never mix with
real ones. Spending comes from the ledger, never from traces.
"""

import logging
import uuid
from collections.abc import Mapping
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Annotated, Any, Literal
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field
from redis.asyncio import Redis
from redis.exceptions import RedisError
from sqlalchemy import ColumnElement, and_, func, select, text, tuple_
from sqlalchemy.ext.asyncio import AsyncSession

from apps.control import teams
from apps.control.alerts import BudgetAlerts, budget_alerts
from apps.control.teams import NotFoundError
from shared.billing import EVALUATOR_POOL, Period, State
from shared.catalog import Catalog
from shared.config import ControlSettings
from shared.dependencies import Dependencies
from shared.models import RequestTrace, SpendAccount, Team, UsageEntry
from shared.providers import HEALTH_PREFIX, ProviderName, health_key
from shared.service import get_dependencies
from shared.teams import TeamKind
from shared.traces import Outcome, PipelineState, read_pipeline

log = logging.getLogger(__name__)
Deps = Annotated[Dependencies, Depends(get_dependencies)]
MAX_RANGE = timedelta(days=92)
MAX_BUCKETS = 1500
AUTO_BUCKETS = 120
LAGGING_SECONDS = 60
EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
ERROR_RATE_BASIS = (
    "failed / (ok + failed). Refused requests (4xx) and requests the client cancelled are not in "
    "either number."
)
PROVIDER_BASIS = (
    "failed / (ok + failed), counting calls to the provider, not requests. Injected chaos, "
    "cancelled calls and requests the provider rejected as invalid are not in either number."
)


class Window(BaseModel):
    start: datetime
    end: datetime
    team_id: uuid.UUID | None


async def _window(
    deps: Deps,
    start: Annotated[
        AwareDatetime | None, Query(alias="from", description="Default: 24 hours before `to`")
    ] = None,
    end: Annotated[
        AwareDatetime | None, Query(alias="to", description="Not included. Default: now")
    ] = None,
    team_id: uuid.UUID | None = None,
) -> Window:
    end = end or datetime.now(UTC)
    try:
        start = start or end - timedelta(days=1)
        too_long = end - start > MAX_RANGE
    except OverflowError:
        raise HTTPException(422, "The dates are out of range") from None
    if start >= end:
        raise HTTPException(422, "`from` must be before `to`")
    if too_long:
        raise HTTPException(422, f"The range can be at most {MAX_RANGE.days} days")
    if team_id is not None:
        async with deps.sessions() as session:
            await teams.get_team(session, team_id)  # 404 instead of a misleading empty result
    return Window(start=start, end=end, team_id=team_id)


InWindow = Annotated[Window, Depends(_window)]


class TraceView(BaseModel):
    """Money and tokens as known when the request ended. See `ledger` in the detail for now."""

    model_config = ConfigDict(from_attributes=True)

    request_id: str
    started_at: datetime
    provider_mode: str
    team_id: uuid.UUID | None
    key_id: uuid.UUID | None
    key_prefix: str | None
    status: int
    outcome: Outcome
    error_code: str | None
    streamed: bool | None
    first_token_ms: int | None
    total_ms: int
    requested_model: str | None
    strategy: str | None
    chaos: str | None
    provider: str | None
    model: str | None
    prompt_version: str | None
    fallback: bool
    repair: str
    input_tokens: int
    output_tokens: int
    cost_inr: Decimal
    billing: str
    cache_result: str | None
    cache_reason: str | None
    cache_similarity: float | None
    shared_rate_limit: bool | None
    agent_run_id: uuid.UUID | None
    agent_step: int | None


class TracePage(BaseModel):
    items: list[TraceView]
    next_cursor: str | None = Field(description="Pass as `cursor` for older traces. null: no more")


class LedgerLine(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    at: datetime
    entry: str
    attempt: int
    provider: str
    model: str
    hold_inr: Decimal
    spend_inr: Decimal
    spend_tokens: int
    input_tokens: int | None
    output_tokens: int | None
    reason: str | None


class TraceDetail(TraceView):
    stored_at: datetime
    redactions: dict[str, int]
    decision: dict[str, Any]
    attempts: list[dict[str, Any]]
    ledger: list[LedgerLine] = Field(description="What the ledger says now, oldest first")
    ledger_inr: Decimal


class Percentiles(BaseModel):
    count: int
    p50: float | None
    p95: float | None


class SummaryView(BaseModel):
    start: datetime
    end: datetime
    requests: int
    ok: int
    failed: int
    refused: int
    cancelled: int
    error_rate: float | None
    error_rate_basis: str = ERROR_RATE_BASIS
    error_codes: dict[str, int]
    total_ms: Percentiles = Field(description="Requests that ended ok, up to their last byte")
    uncached_total_ms: Percentiles = Field(description="The same without cache hits")
    first_token_ms: Percentiles = Field(description="Streams that ended ok")
    cache_hits: int
    cache_misses: int
    cache_hit_rate: float | None = Field(description="hits / (hits + misses)")
    fallbacks: int
    repairs: int


class Bucket(BaseModel):
    at: datetime
    requests: int
    failed: int
    total_ms: Percentiles
    first_token_ms: Percentiles


class SeriesView(BaseModel):
    bucket_seconds: int
    buckets: list[Bucket]


class ProviderView(BaseModel):
    provider: ProviderName
    model: str
    breaker: Literal["closed", "open", "unknown"]
    opened_at: datetime | None
    calls: int
    ok: int
    failed: int
    error_rate: float | None
    failures: dict[str, int]
    duration_ms: Percentiles = Field(
        description="Calls that worked. For streams, up to the first output"
    )


class ProvidersView(BaseModel):
    error_rate_basis: str = PROVIDER_BASIS
    models: list[ProviderView]


class TeamSpend(BaseModel):
    team_id: uuid.UUID
    team_name: str
    team_kind: str
    spend_inr: Decimal
    estimated_inr: Decimal = Field(description="Part of spend_inr that no provider confirmed")
    spend_tokens: int
    calls: int


class SpendView(BaseModel):
    """From the ledger, by the time each call was charged."""

    start: datetime
    end: datetime
    total_inr: Decimal
    teams: list[TeamSpend]


class TeamBudget(BaseModel):
    team_id: uuid.UUID
    team_name: str
    budget_inr: Decimal
    spent_inr: Decimal
    reserved_inr: Decimal
    remaining_inr: Decimal
    used: float = Field(description="Spent and reserved, out of the budget. 1 if the budget is 0")
    alerts: BudgetAlerts | None = Field(description="None if the team has never set alerts")


class EvaluatorPool(BaseModel):
    """The one budget all evaluator teams share, whatever each was given, and those teams."""

    budget_inr: Decimal
    spent_inr: Decimal
    reserved_inr: Decimal
    remaining_inr: Decimal
    used: float = Field(description="Spent and reserved, out of the budget. 1 if the budget is 0")
    active_teams: int = Field(description="Not yet expired")
    expired_teams: int = Field(description="Expired but not yet retired by the cleanup command")
    teams_last_hour: int


class BudgetsView(BaseModel):
    """This month's budgets of active standard teams, closest to their limit first, and the
    evaluator pool."""

    period: date
    resets_at: datetime
    teams: list[TeamBudget]
    evaluators: EvaluatorPool


class PipelineHealth(BaseModel):
    """How well traces travel. None of this affects answers or billing."""

    state: Literal["ok", "degraded", "unavailable"]
    problems: list[str]
    pipeline: PipelineState | None


def _rate(part: int, whole: int) -> float | None:
    return part / whole if whole else None


def _percentiles(label: str, value: Any, only: ColumnElement[bool]) -> list[ColumnElement[Any]]:
    measured = and_(only, value.is_not(None))
    return [
        func.count().filter(measured).label(f"{label}_count"),
        func.percentile_cont(0.5).within_group(value).filter(measured).label(f"{label}_p50"),
        func.percentile_cont(0.95).within_group(value).filter(measured).label(f"{label}_p95"),
    ]


def _read_percentiles(label: str, row: Mapping[str, Any]) -> Percentiles:
    return Percentiles(
        count=row[f"{label}_count"], p50=row[f"{label}_p50"], p95=row[f"{label}_p95"]
    )


def _count(condition: ColumnElement[bool], label: str) -> ColumnElement[int]:
    return func.count().filter(condition).label(label)


def _make_cursor(row: RequestTrace) -> str:
    return f"{(row.started_at - EPOCH) // timedelta(microseconds=1)}-{row.id}"


def _read_cursor(cursor: str) -> tuple[datetime, int]:
    try:
        moment, row_id = (int(part) for part in cursor.split("-"))
        if not 0 <= row_id < 2**63:
            raise ValueError
        return EPOCH + timedelta(microseconds=moment), row_id
    except (ValueError, OverflowError):
        raise HTTPException(422, "`cursor` must be a next_cursor from an earlier answer") from None


def _bucket_seconds(window: Window, wanted: int | None) -> int:
    span = (window.end - window.start).total_seconds()
    choices = (60, 300, 900, 3600, 21_600, 86_400)
    seconds = wanted or next((c for c in choices if span / c <= AUTO_BUCKETS), choices[-1])
    if span / seconds > MAX_BUCKETS:
        raise HTTPException(422, f"That is more than {MAX_BUCKETS} buckets. Use larger ones")
    return seconds


async def _breakers(
    redis: Redis, catalog: Catalog, mode: str
) -> dict[str, tuple[Literal["closed", "open", "unknown"], datetime | None]]:
    """Open means that it opened and no later call has succeeded yet."""
    prefix = f"{HEALTH_PREFIX}:{mode}"
    try:
        async with redis.pipeline(transaction=False) as pipe:
            for model in catalog.models:
                pipe.hget(health_key(prefix, "breaker", model.provider, model.id), "opened_at")
            opened = await pipe.execute()
    except (RedisError, OSError):
        log.warning("breaker_state_unavailable", exc_info=True)
        return {model.id: ("unknown", None) for model in catalog.models}
    return {
        model.id: ("open", EPOCH + timedelta(milliseconds=int(at))) if at else ("closed", None)
        for model, at in zip(catalog.models, opened, strict=True)
    }


def _problems(pipeline: PipelineState) -> list[str]:
    found = []
    gateways = [i for i in pipeline.instances if i.get("role") == "gateway"]
    workers = [i for i in pipeline.instances if i.get("role") == "worker"]
    if not gateways:
        found.append("no_gateway_reporting")
    if any(g.get("transport") != "ok" for g in gateways):
        found.append("trace_transport_unavailable")
    if any(g.get("rate_limit_store") != "ok" for g in gateways):
        found.append("rate_limit_store_unavailable")
    if not workers:
        found.append("no_worker_running")
    if any(w.get("database") != "ok" for w in workers):
        found.append("trace_database_unavailable")
    if (pipeline.oldest_seconds or 0) > LAGGING_SECONDS:
        found.append("worker_lagging")
    return found


def create_reports_router(settings: ControlSettings, catalog: Catalog) -> APIRouter:
    router = APIRouter()
    mode = settings.provider_mode.value
    zone = ZoneInfo(settings.billing_timezone)

    def within(window: Window) -> ColumnElement[bool]:
        found = and_(
            RequestTrace.provider_mode == mode,
            RequestTrace.started_at >= window.start,
            RequestTrace.started_at < window.end,
        )
        return (
            found if window.team_id is None else and_(found, RequestTrace.team_id == window.team_id)
        )

    ok = RequestTrace.outcome == Outcome.OK.value
    uncached = and_(ok, func.coalesce(RequestTrace.cache_result, "") != "hit")

    @router.get("/traces")
    async def list_traces(
        deps: Deps,
        window: InWindow,
        outcome: Outcome | None = None,
        error_code: Annotated[str | None, Query(max_length=64)] = None,
        provider: ProviderName | None = None,
        model: Annotated[str | None, Query(max_length=200)] = None,
        cache_result: Literal["hit", "miss", "bypass"] | None = None,
        fallback: bool | None = None,
        agent_run_id: uuid.UUID | None = None,
        cursor: Annotated[str | None, Query(max_length=64)] = None,
        limit: Annotated[int, Query(ge=1, le=200)] = 50,
    ) -> TracePage:
        """Newest first. `provider` and `model` are those of the answer."""
        query = select(RequestTrace).where(within(window))
        wanted: dict[Any, Any] = {
            RequestTrace.outcome: outcome and outcome.value,
            RequestTrace.error_code: error_code,
            RequestTrace.provider: provider and provider.value,
            RequestTrace.model: model,
            RequestTrace.cache_result: cache_result,
            RequestTrace.fallback: fallback,
            RequestTrace.agent_run_id: agent_run_id,
        }
        query = query.where(*[column == v for column, v in wanted.items() if v is not None])
        order = tuple_(RequestTrace.started_at, RequestTrace.id)
        if cursor is not None:
            query = query.where(order < tuple_(*_read_cursor(cursor)))
        query = query.order_by(RequestTrace.started_at.desc(), RequestTrace.id.desc())
        async with deps.sessions() as session:
            rows = list(await session.scalars(query.limit(limit + 1)))
        page = rows[:limit]
        return TracePage(
            items=[TraceView.model_validate(row) for row in page],
            next_cursor=_make_cursor(page[-1]) if len(rows) > limit else None,
        )

    @router.get("/traces/health")
    async def trace_health(deps: Deps) -> PipelineHealth:
        try:
            pipeline = await read_pipeline(deps.redis, settings.trace_stream)
        except (RedisError, OSError):
            log.warning("trace_pipeline_unavailable", exc_info=True)
            return PipelineHealth(
                state="unavailable", problems=["trace_transport_unavailable"], pipeline=None
            )
        problems = _problems(pipeline)
        return PipelineHealth(
            state="degraded" if problems else "ok", problems=problems, pipeline=pipeline
        )

    @router.get("/traces/{request_id}")
    async def get_trace(request_id: str, deps: Deps) -> TraceDetail:
        by_request = RequestTrace.request_id == request_id
        async with deps.sessions() as session:
            row = await session.scalar(select(RequestTrace).where(by_request))
            if row is None:
                raise NotFoundError("Trace not found. New ones can take a few seconds to arrive")
            ledger = list(
                await session.scalars(
                    select(UsageEntry)
                    .where(UsageEntry.request_id == request_id)
                    .order_by(UsageEntry.id)
                )
            )
        view = TraceView.model_validate(row).model_dump()
        return TraceDetail(
            **view,
            stored_at=row.stored_at,
            redactions=row.redactions,
            decision=row.decision,
            attempts=row.attempts,
            ledger=[LedgerLine.model_validate(entry) for entry in ledger],
            ledger_inr=sum((entry.spend_inr for entry in ledger), Decimal(0)),
        )

    @router.get("/metrics/summary")
    async def get_summary(deps: Deps, window: InWindow) -> SummaryView:
        query = select(
            func.count().label("requests"),
            *[_count(RequestTrace.outcome == o.value, o.value) for o in Outcome],
            _count(RequestTrace.cache_result == "hit", "cache_hits"),
            _count(RequestTrace.cache_result == "miss", "cache_misses"),
            _count(RequestTrace.fallback.is_(True), "fallbacks"),
            _count(RequestTrace.repair != "none", "repairs"),
            *_percentiles("total", RequestTrace.total_ms, ok),
            *_percentiles("uncached", RequestTrace.total_ms, uncached),
            *_percentiles("first", RequestTrace.first_token_ms, ok),
        ).where(within(window))
        codes = (
            select(RequestTrace.error_code, func.count())
            .where(within(window), RequestTrace.error_code.is_not(None))
            .group_by(RequestTrace.error_code)
            .order_by(func.count().desc(), RequestTrace.error_code)
        )
        async with deps.sessions() as session:
            row = dict((await session.execute(query)).one()._mapping)
            error_codes = {str(code): count for code, count in await session.execute(codes)}
        plain = {k: v for k, v in row.items() if k in SummaryView.model_fields}
        return SummaryView(
            start=window.start,
            end=window.end,
            **plain,
            error_rate=_rate(row["failed"], row["ok"] + row["failed"]),
            error_codes=error_codes,
            total_ms=_read_percentiles("total", row),
            uncached_total_ms=_read_percentiles("uncached", row),
            first_token_ms=_read_percentiles("first", row),
            cache_hit_rate=_rate(row["cache_hits"], row["cache_hits"] + row["cache_misses"]),
        )

    @router.get("/metrics/series")
    async def get_series(
        deps: Deps, window: InWindow, bucket_seconds: Annotated[int | None, Query(ge=60)] = None
    ) -> SeriesView:
        """The same figures over time. Periods without requests are included, with nulls."""
        seconds = _bucket_seconds(window, bucket_seconds)
        size = timedelta(seconds=seconds)
        origin = datetime.combine(date(2000, 1, 1), datetime.min.time(), zone).astimezone(UTC)
        at = func.date_bin(size, RequestTrace.started_at, origin).label("at")
        query = (
            select(
                at,
                func.count().label("requests"),
                _count(RequestTrace.outcome == Outcome.FAILED.value, "failed"),
                *_percentiles("total", RequestTrace.total_ms, ok),
                *_percentiles("first", RequestTrace.first_token_ms, ok),
            )
            .where(within(window))
            .group_by(at)
        )
        async with deps.sessions() as session:
            rows = {row["at"]: row for row in (await session.execute(query)).mappings()}
        nothing = Percentiles(count=0, p50=None, p95=None)
        buckets, moment = [], origin + (window.start - origin) // size * size
        while moment < window.end:
            row = rows.get(moment)
            buckets.append(
                Bucket(
                    at=moment,
                    requests=row["requests"] if row else 0,
                    failed=row["failed"] if row else 0,
                    total_ms=_read_percentiles("total", dict(row)) if row else nothing,
                    first_token_ms=_read_percentiles("first", dict(row)) if row else nothing,
                )
            )
            moment += size
        return SeriesView(bucket_seconds=seconds, buckets=buckets)

    @router.get("/metrics/providers")
    async def get_providers(deps: Deps, window: InWindow) -> ProvidersView:
        async with deps.sessions() as session:
            outcomes, durations = await _provider_calls(session, mode, window)
        breakers = await _breakers(deps.redis, catalog, mode)
        views = []
        for model in catalog.models:
            seen = outcomes.get(model.id, {})
            worked = sum(seen.get(name, 0) for name in WORKED)
            failures = {k: v for k, v in sorted(seen.items()) if k not in (*WORKED, *NEITHER)}
            failed = sum(failures.values())
            breaker, opened_at = breakers[model.id]
            views.append(
                ProviderView(
                    provider=model.provider,
                    model=model.id,
                    breaker=breaker,
                    opened_at=opened_at,
                    calls=sum(count for name, count in seen.items() if name != "chaos"),
                    ok=worked,
                    failed=failed,
                    error_rate=_rate(failed, worked + failed),
                    failures=failures,
                    duration_ms=durations.get(model.id, Percentiles(count=0, p50=None, p95=None)),
                )
            )
        return ProvidersView(models=views)

    @router.get("/metrics/spend")
    async def get_spend(
        deps: Deps, window: InWindow, limit: Annotated[int, Query(ge=1, le=200)] = 50
    ) -> SpendView:
        """Teams by spending, highest first. `total_inr` covers all of them, whatever the limit."""
        charged = UsageEntry.entry.in_([State.SETTLED.value, State.ESTIMATED.value])
        estimated = UsageEntry.entry == State.ESTIMATED.value
        condition = and_(
            UsageEntry.provider_mode == mode,
            UsageEntry.at >= window.start,
            UsageEntry.at < window.end,
            charged,
            *([UsageEntry.team_id == window.team_id] if window.team_id else []),
        )
        spend = func.sum(UsageEntry.spend_inr)
        query = (
            select(
                Team.id.label("team_id"),
                Team.name.label("team_name"),
                Team.kind.label("team_kind"),
                spend.label("spend_inr"),
                func.coalesce(spend.filter(estimated), 0).label("estimated_inr"),
                func.sum(UsageEntry.spend_tokens).label("spend_tokens"),
                func.count().label("calls"),
            )
            .join(Team, Team.id == UsageEntry.team_id)
            .where(condition)
            .group_by(Team.id)
            .order_by(spend.desc(), Team.id)
            .limit(limit)
        )
        async with deps.sessions() as session:
            rows = (await session.execute(query)).mappings().all()
            total = await session.scalar(select(spend).where(condition))
        return SpendView(
            start=window.start,
            end=window.end,
            total_inr=total or Decimal(0),
            teams=[TeamSpend(**row) for row in rows],
        )

    @router.get("/metrics/budgets")
    async def get_budgets(
        deps: Deps,
        limit: Annotated[int, Query(ge=1, le=200)] = 50,
        team_id: Annotated[uuid.UUID | None, Query(description="Only this team")] = None,
    ) -> BudgetsView:
        period = Period.at(datetime.now(UTC), zone)
        spent = func.coalesce(SpendAccount.spent_inr, 0)
        reserved = func.coalesce(SpendAccount.reserved_inr, 0)
        used = func.coalesce((spent + reserved) / func.nullif(Team.monthly_budget_inr, 0), 1)
        query = (
            select(Team.id, Team.name, Team.monthly_budget_inr, spent, reserved, used)
            .outerjoin(
                SpendAccount,
                and_(
                    SpendAccount.account_id == Team.id,
                    SpendAccount.provider_mode == mode,
                    SpendAccount.period == period.start,
                ),
            )
            .where(Team.kind == TeamKind.STANDARD.value, Team.active.is_(True))
            .order_by(used.desc(), Team.name, Team.id)
            .limit(limit)
        )
        if team_id is not None:
            query = query.where(Team.id == team_id)
        now = datetime.now(UTC)
        evaluator = Team.kind == TeamKind.EVALUATOR.value
        counts = select(
            func.count().filter(evaluator, Team.active.is_(True), Team.expires_at > now),
            func.count().filter(evaluator, Team.active.is_(True), Team.expires_at <= now),
            func.count().filter(evaluator, Team.created_at > now - timedelta(hours=1)),
        )
        pool_spend = select(SpendAccount.spent_inr, SpendAccount.reserved_inr).where(
            SpendAccount.account_id == EVALUATOR_POOL,
            SpendAccount.provider_mode == mode,
            SpendAccount.period == period.start,
        )
        async with deps.sessions() as session:
            rows = (await session.execute(query)).all()
            alerting = await budget_alerts(session, [row[0] for row in rows])
            active, expired, recent = (await session.execute(counts)).one()
            pool_row = (await session.execute(pool_spend)).one_or_none()
        pool_spent, pool_held = pool_row or (Decimal(0), Decimal(0))
        pool_budget = settings.eval_monthly_budget_inr
        pool = EvaluatorPool(
            budget_inr=pool_budget,
            spent_inr=pool_spent,
            reserved_inr=pool_held,
            remaining_inr=max(pool_budget - pool_spent - pool_held, Decimal(0)),
            used=float((pool_spent + pool_held) / pool_budget) if pool_budget else 1.0,
            active_teams=active,
            expired_teams=expired,
            teams_last_hour=recent,
        )
        return BudgetsView(
            period=period.start,
            resets_at=period.resets_at,
            evaluators=pool,
            teams=[
                TeamBudget(
                    team_id=team_id,
                    team_name=name,
                    budget_inr=budget,
                    spent_inr=spent_inr,
                    reserved_inr=held,
                    remaining_inr=max(budget - spent_inr - held, Decimal(0)),
                    used=float(share),
                    alerts=alerting.get(team_id),
                )
                for team_id, name, budget, spent_inr, held, share in rows
            ],
        )

    return router


# How an attempt's outcome counts. Anything else is a failure of the provider.
WORKED = ("ok", "invalid_output")  # it answered, although the answer broke the client's schema
NEITHER = ("chaos", "cancelled", "deadline", "rejected", "started")


async def _provider_calls(
    session: AsyncSession, mode: str, window: Window
) -> tuple[dict[str, dict[str, int]], dict[str, Percentiles]]:
    source = """
        FROM request_traces AS t, jsonb_array_elements(t.attempts) AS a
        WHERE t.provider_mode = :mode AND t.started_at >= :start AND t.started_at < :end
          AND (CAST(:team AS uuid) IS NULL OR t.team_id = CAST(:team AS uuid))
    """
    values = {
        "mode": mode,
        "start": window.start,
        "end": window.end,
        "team": window.team_id,
    }
    counts = await session.execute(
        text(f"SELECT a->>'model', a->>'outcome', count(*) {source} GROUP BY 1, 2"), values
    )
    outcomes: dict[str, dict[str, int]] = {}
    for model, outcome, count in counts:
        outcomes.setdefault(model, {})[outcome] = count
    ms = "CAST(a->>'duration_ms' AS integer)"
    rows = await session.execute(
        text(
            f"SELECT a->>'model', count({ms}), "
            f"percentile_cont(0.5) WITHIN GROUP (ORDER BY {ms}), "
            f"percentile_cont(0.95) WITHIN GROUP (ORDER BY {ms}) "
            f"{source} AND a->>'outcome' IN ('ok', 'invalid_output') GROUP BY 1"
        ),
        values,
    )
    durations = {
        model: Percentiles(count=count, p50=p50, p95=p95) for model, count, p50, p95 in rows
    }
    return outcomes, durations
