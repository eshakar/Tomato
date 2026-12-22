"""Shadow traffic settings and the paired report.

Turning shadow traffic on for a team makes, once, a team of kind `shadow` owned by it. Shadow calls
are charged to that team, so its monthly budget is the shadow limit and production budgets never
pay for them. The gateway samples and sends the copies (apps/gateway/shadow.py); this module only
changes settings and reads results: numbers per pair, and costs from the ledger.
"""

import statistics
import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Annotated, Any
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import AwareDatetime, BaseModel, Field
from redis.exceptions import RedisError
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from apps.control import teams
from apps.control.reports import MAX_RANGE
from apps.control.sessions import actor
from apps.control.teams import NotFoundError
from shared.billing import Period, State
from shared.catalog import Catalog
from shared.config import ControlSettings
from shared.dependencies import Dependencies
from shared.models import ShadowConfig, ShadowResult, SpendAccount, Team, UsageEntry
from shared.service import get_dependencies
from shared.shadow import ShadowSettings, ShadowStatus, paired
from shared.teams import TeamConfig, TeamConfigPatch, TeamKind

Deps = Annotated[Dependencies, Depends(get_dependencies)]
CLOSE = 0.8  # similarity at or above which two answers are counted as saying the same thing
MAX_ROWS = 100_000


class ShadowView(BaseModel):
    team_id: uuid.UUID
    shadow_team_id: uuid.UUID = Field(description="Its spending is the shadow spending")
    model: str
    sample_rate: float
    enabled: bool
    monthly_budget_inr: Decimal
    spent_this_month_inr: Decimal
    reserved_now_inr: Decimal
    updated_at: datetime
    updated_by: str


class Spread(BaseModel):
    count: int
    p50: float | None
    p95: float | None


class Difference(BaseModel):
    """Shadow minus production, per pair. An interval that includes 0 shows no clear difference."""

    pairs: int
    mean: float
    low: float | None = Field(description="95% interval; null with one pair")
    high: float | None
    median: float


class Quality(BaseModel):
    pairs_scored: int = Field(description="Pairs where both answers had text to compare")
    similarity_mean: float | None
    similarity_p10: float | None
    close_share: float | None = Field(description=f"Pairs with similarity at least {CLOSE}")
    production_refusals: int
    shadow_refusals: int
    shadow_cut_off: int = Field(description="Shadow answers that stopped at the output limit")
    schema_pairs: int = Field(description="Pairs where a JSON schema was asked for")
    production_valid: int
    shadow_valid: int
    length_ratio_median: float | None = Field(description="Shadow characters / production")


class PairGroup(BaseModel):
    production_model: str
    shadow_model: str
    statuses: dict[str, int]
    production_ms: Spread
    shadow_ms: Spread
    latency_ms: Difference | None
    production_inr: Decimal = Field(description="Answered pairs, from the ledger")
    shadow_inr: Decimal
    cost_inr: Difference | None
    quality: Quality


class ShadowReport(BaseModel):
    settings: ShadowView | None
    start: datetime
    end: datetime
    provider_mode: str
    groups: list[PairGroup]
    shadow_spend_inr: Decimal = Field(description="Everything the shadow team was charged")
    queue: dict[str, int] | None = Field(
        description="All gateways since their counters began: queued, dropped, skipped and why"
    )
    notes: list[str]


def _spread(values: list[float]) -> Spread:
    if not values:
        return Spread(count=0, p50=None, p95=None)
    ordered = sorted(values)
    p95 = ordered[min(len(ordered) - 1, round(0.95 * (len(ordered) - 1)))]
    return Spread(count=len(ordered), p50=statistics.median(ordered), p95=p95)


def _difference(values: list[float]) -> Difference | None:
    found = paired(values)
    if found is None:
        return None
    finite = found.n > 1
    return Difference(
        pairs=found.n,
        mean=found.mean,
        low=found.low if finite else None,
        high=found.high if finite else None,
        median=found.median,
    )


async def _view(
    session: AsyncSession, config: ShadowConfig, mode: str, zone: ZoneInfo
) -> ShadowView:
    shadow = await teams.get_team(session, config.shadow_team_id)
    period = Period.at(datetime.now(UTC), zone)
    account = await session.get(SpendAccount, (shadow.id, mode, period.start))
    return ShadowView(
        team_id=config.team_id,
        shadow_team_id=shadow.id,
        model=config.model,
        sample_rate=config.sample_rate,
        enabled=config.enabled,
        monthly_budget_inr=shadow.monthly_budget_inr,
        spent_this_month_inr=account.spent_inr if account else Decimal(0),
        reserved_now_inr=account.reserved_inr if account else Decimal(0),
        updated_at=config.updated_at,
        updated_by=config.updated_by,
    )


async def configure(
    session: AsyncSession, team_id: uuid.UUID, body: ShadowSettings, catalog: Catalog, *, by: str
) -> ShadowConfig:
    team = await teams.get_team(session, team_id, lock=True)
    if team.kind != TeamKind.STANDARD.value:
        raise HTTPException(422, "Only a standard team can have shadow traffic")
    model = catalog.find(body.model)
    if model is None:
        raise HTTPException(422, "The shadow model must be one of the catalog's models")
    config = await session.get(ShadowConfig, team_id, with_for_update=True)
    if config is None:
        limits = TeamConfig(
            rpm=0,  # it has no key, so nothing can call as it from outside
            monthly_token_cap=None,
            monthly_budget_inr=body.monthly_budget_inr,
            allowed_models=[model.id],
            cache_enabled=False,
        )
        shadow = Team(
            name=f"shadow of {team.id}",
            kind=TeamKind.SHADOW.value,
            owner_team_id=team.id,
            **limits.model_dump(),
        )
        session.add(shadow)
        await session.flush()
        teams.record(session, by, "team.created", shadow.id, kind=shadow.kind, owner=str(team.id))
        config = ShadowConfig(team_id=team_id, shadow_team_id=shadow.id)
        session.add(config)
    else:
        patch = TeamConfigPatch(
            monthly_budget_inr=body.monthly_budget_inr, allowed_models=[model.id]
        )
        await teams.update_team(
            session,
            config.shadow_team_id,
            actor=by,
            expected_version=None,
            config=patch,
            name=None,
            active=True,
        )
    config.model = model.id
    config.sample_rate = body.sample_rate
    config.enabled = body.enabled
    config.updated_by = by
    config.updated_at = datetime.now(UTC)  # also tells every gateway, through the trigger
    teams.record(
        session,
        by,
        "shadow.configured",
        team_id,
        model=model.id,
        sample_rate=body.sample_rate,
        monthly_budget_inr=str(body.monthly_budget_inr),
        enabled=body.enabled,
    )
    await session.flush()
    return config


async def _config(session: AsyncSession, team_id: uuid.UUID) -> ShadowConfig | None:
    await teams.get_team(session, team_id)
    return await session.get(ShadowConfig, team_id)


def create_shadow_router(settings: ControlSettings, catalog: Catalog) -> APIRouter:
    router = APIRouter(prefix="/teams/{team_id}/shadow")
    mode = settings.provider_mode.value
    zone = ZoneInfo(settings.billing_timezone)

    @router.get("")
    async def show(team_id: uuid.UUID, deps: Deps) -> ShadowView:
        async with deps.sessions() as session:
            config = await _config(session, team_id)
            if config is None:
                raise NotFoundError("This team has no shadow traffic")
            return await _view(session, config, mode, zone)

    @router.put("")
    async def set_shadow(team_id: uuid.UUID, body: ShadowSettings, deps: Deps) -> ShadowView:
        """Copies a sampled share of answered requests to `model` from now, within its budget."""
        async with deps.sessions.begin() as session:
            config = await configure(session, team_id, body, catalog, by=actor())
            return await _view(session, config, mode, zone)

    @router.delete("")
    async def stop(team_id: uuid.UUID, deps: Deps) -> ShadowView:
        """Stops copying at once. Results and the shadow team's spending are kept."""
        async with deps.sessions.begin() as session:
            config = await _config(session, team_id)
            if config is None:
                raise NotFoundError("This team has no shadow traffic")
            await session.refresh(config, with_for_update=True)
            if config.enabled:
                config.enabled = False
                config.updated_by = actor()
                config.updated_at = datetime.now(UTC)
                teams.record(session, actor(), "shadow.stopped", team_id)
                await session.flush()
            return await _view(session, config, mode, zone)

    @router.get("/report")
    async def report(
        team_id: uuid.UUID,
        deps: Deps,
        start: Annotated[
            AwareDatetime | None, Query(alias="from", description="Default: 7 days before `to`")
        ] = None,
        end: Annotated[
            AwareDatetime | None, Query(alias="to", description="Not included. Default: now")
        ] = None,
    ) -> ShadowReport:
        """Each production model and its shadow: latency, cost and quality, pair by pair."""
        end = end or datetime.now(UTC)
        start = start or end - timedelta(days=7)
        if start >= end:
            raise HTTPException(422, "`from` must be before `to`")
        if end - start > MAX_RANGE:
            raise HTTPException(422, f"The range can be at most {MAX_RANGE.days} days")
        charged = UsageEntry.entry.in_([State.SETTLED.value, State.ESTIMATED.value])

        def cost(request_id: Any, team: Any) -> Any:
            return (
                select(func.coalesce(func.sum(UsageEntry.spend_inr), 0))
                .where(
                    UsageEntry.request_id == request_id,
                    UsageEntry.team_id == team,
                    UsageEntry.provider_mode == mode,
                    charged,
                )
                .scalar_subquery()
            )

        rows_query = (
            select(
                ShadowResult,
                cost(ShadowResult.request_id, ShadowResult.team_id).label("production_inr"),
                cost(ShadowResult.shadow_request_id, ShadowResult.shadow_team_id).label(
                    "shadow_inr"
                ),
            )
            .where(
                ShadowResult.team_id == team_id,
                ShadowResult.provider_mode == mode,
                ShadowResult.at >= start,
                ShadowResult.at < end,
            )
            .order_by(ShadowResult.at)
            .limit(MAX_ROWS)
        )
        async with deps.sessions() as session:
            config = await _config(session, team_id)
            view = await _view(session, config, mode, zone) if config else None
            rows = (await session.execute(rows_query)).all()
            spend = Decimal(0)
            if config:
                spend = await session.scalar(
                    select(func.coalesce(func.sum(UsageEntry.spend_inr), 0)).where(
                        UsageEntry.team_id == config.shadow_team_id,
                        UsageEntry.provider_mode == mode,
                        UsageEntry.at >= start,
                        UsageEntry.at < end,
                        charged,
                    )
                ) or Decimal(0)
        groups: dict[tuple[str, str], list[Any]] = {}
        for row in rows:
            result = row[0]
            groups.setdefault((result.production_model, result.shadow_model), []).append(row)
        views = [_group(key, members) for key, members in sorted(groups.items())]
        queue: dict[str, int] | None
        try:
            totals = await deps.redis.hgetall(f"{settings.trace_stream}:totals")
            named = {
                (name.decode() if isinstance(name, bytes) else str(name)): int(count)
                for name, count in totals.items()
            }
            queue = {
                name.removeprefix("shadow_"): count
                for name, count in sorted(named.items())
                if name.startswith("shadow_")
            }
        except (RedisError, OSError):
            queue = None
        notes = [
            "Pairs are only for answers the model gave in production. Cache hits, requests with "
            "tools or chaos, and requests to the shadow model itself are never copied.",
            "Both times are the answering provider call, from sending it to its last output. "
            "Neither includes the gateway's own work, ledger holds or earlier failed attempts.",
            f"Similarity is the cosine of the cache encoder's vectors for the first "
            f"characters of each answer; {CLOSE} or more is counted as close. It measures "
            "agreement with production, not correctness.",
        ]
        if len(rows) == MAX_ROWS:
            notes.append(f"Only the first {MAX_ROWS:,} results in the range are included.")
        return ShadowReport(
            settings=view,
            start=start,
            end=end,
            provider_mode=mode,
            groups=views,
            shadow_spend_inr=Decimal(spend),
            queue=queue,
            notes=notes,
        )

    return router


def _group(key: tuple[str, str], rows: list[Any]) -> PairGroup:
    statuses: dict[str, int] = {}
    for row in rows:
        statuses[row[0].status] = statuses.get(row[0].status, 0) + 1
    answered = [row for row in rows if row[0].status == ShadowStatus.ANSWERED.value]
    results = [row[0] for row in answered]
    scored = [r.similarity for r in results if r.similarity is not None]
    schema = [r for r in results if r.schema_asked]
    ratios = [
        r.shadow_chars / r.production_chars
        for r in results
        if r.shadow_chars is not None and r.production_chars
    ]
    production_inr = sum((Decimal(row.production_inr) for row in answered), Decimal(0))
    shadow_inr = sum((Decimal(row.shadow_inr) for row in answered), Decimal(0))
    return PairGroup(
        production_model=key[0],
        shadow_model=key[1],
        statuses=statuses,
        production_ms=_spread([r.production_ms for r in results]),
        shadow_ms=_spread([r.shadow_ms for r in results if r.shadow_ms is not None]),
        latency_ms=_difference(
            [r.shadow_ms - r.production_ms for r in results if r.shadow_ms is not None]
        ),
        production_inr=production_inr,
        shadow_inr=shadow_inr,
        cost_inr=_difference(
            [float(Decimal(row.shadow_inr) - Decimal(row.production_inr)) for row in answered]
        ),
        quality=Quality(
            pairs_scored=len(scored),
            similarity_mean=statistics.fmean(scored) if scored else None,
            similarity_p10=sorted(scored)[len(scored) // 10] if scored else None,
            close_share=sum(s >= CLOSE for s in scored) / len(scored) if scored else None,
            production_refusals=sum(r.production_refusal for r in results),
            shadow_refusals=sum(bool(r.shadow_refusal) for r in results),
            shadow_cut_off=sum(r.shadow_finish_reason == "length" for r in results),
            schema_pairs=len(schema),
            production_valid=sum(bool(r.production_valid) for r in schema),
            shadow_valid=sum(bool(r.shadow_valid) for r in schema),
            length_ratio_median=statistics.median(ratios) if ratios else None,
        ),
    )
