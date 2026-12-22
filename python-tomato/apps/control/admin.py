"""/api/admin/*: every route needs the admin token or a console session."""

import uuid
from collections.abc import Awaitable, Callable
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Query, Response
from pydantic import BaseModel, ConfigDict, Field, StringConstraints
from sqlalchemy import delete, func, select

from apps.control import teams
from apps.control.sessions import Role, actor, role
from shared.billing import Ledger
from shared.catalog import Catalog
from shared.dependencies import Dependencies
from shared.models import ApiKey, AuditEntry, CacheCount, CacheEntry, Team, UsageEntry
from shared.service import get_dependencies
from shared.teams import TeamConfig, TeamConfigPatch, TeamKind

TeamName = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=100)]
Deps = Annotated[Dependencies, Depends(get_dependencies)]
Limit = Annotated[int, Query(ge=1, le=200)]


class FromRow(BaseModel):
    model_config = ConfigDict(from_attributes=True)


class TeamCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: TeamName
    config: TeamConfig = Field(default_factory=TeamConfig)


class TeamUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: TeamName | None = None
    active: bool | None = None
    config: TeamConfigPatch = Field(default_factory=TeamConfigPatch)
    expected_version: int | None = Field(
        default=None, description="Refuse with 409 if the team has changed since this version"
    )


class TeamView(BaseModel):
    id: uuid.UUID
    name: str
    kind: TeamKind
    active: bool
    expires_at: datetime | None
    config_version: int
    config: TeamConfig
    created_at: datetime

    @classmethod
    def of(cls, team: Team) -> "TeamView":
        return cls(
            id=team.id,
            name=team.name,
            kind=TeamKind(team.kind),
            active=team.active,
            expires_at=team.expires_at,
            config_version=team.config_version,
            config=TeamConfig.model_validate(team),
            created_at=team.created_at,
        )


class KeyView(FromRow):
    id: uuid.UUID
    team_id: uuid.UUID
    prefix: str
    created_at: datetime
    revoked_at: datetime | None


class IssuedKey(KeyView):
    api_key: str = Field(description="Shown this once. It cannot be retrieved again.")


class RotateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    overlap_seconds: int = Field(
        default=0, ge=0, le=86_400, description="How long the old key keeps working"
    )


class AuditView(FromRow):
    id: int
    at: datetime
    actor: str
    action: str
    team_id: uuid.UUID | None
    detail: dict[str, Any]


class UsageView(BaseModel):
    """This month. `reserved` is held for calls in progress, or whose usage is not known yet."""

    period: date
    resets_at: datetime
    budget_inr: Decimal
    spent_inr: Decimal
    reserved_inr: Decimal
    remaining_inr: Decimal
    token_cap: int | None
    spent_tokens: int
    reserved_tokens: int


class LedgerView(FromRow):
    id: int
    at: datetime
    entry: str
    attempt_id: uuid.UUID
    key_id: uuid.UUID
    request_id: str
    attempt: int
    provider: str
    model: str
    provider_mode: str
    period: date
    hold_inr: Decimal
    hold_tokens: int
    spend_inr: Decimal
    spend_tokens: int
    input_tokens: int | None
    cached_input_tokens: int | None
    cache_write_tokens: int | None
    output_tokens: int | None
    reasoning_tokens: int | None
    reason: str | None


class CacheView(BaseModel):
    """Counted per UTC day, a few seconds late. Bypassed requests never looked in the cache."""

    since: date
    entries: int = Field(description="Answers that can still be used")
    hits: int
    misses: int
    hit_rate: float | None = Field(description="hits / (hits + misses). null without either")
    miss_reasons: dict[str, int]
    bypass_reasons: dict[str, int]


class ModelView(BaseModel):
    """What a team can be routed to. Prices are those in force today."""

    id: str
    provider: str
    quality_score: int = Field(description="Set by the operator, not measured")
    tools: bool
    input_inr_per_million: Decimal
    output_inr_per_million: Decimal


class CatalogView(BaseModel):
    pricing_version: str
    models: list[ModelView]


class CacheCleared(BaseModel):
    removed: int


class RoleView(BaseModel):
    role: Role
    can_change: bool = Field(description="Whether this credential may change anything")


def _canonical_models(catalog: Catalog, names: list[str]) -> list[str]:
    """Stores catalogue ids, and refuses names that would silently match nothing."""
    models = [catalog.find(name) for name in names]
    if None in models:
        known = ", ".join(model.id for model in catalog.models)
        raise HTTPException(422, f"allowed_models has an unknown name. Known models: {known}")
    return list(dict.fromkeys(model.id for model in models if model))


def create_admin_router(
    require_admin: Callable[..., Awaitable[None]],
    catalog: Catalog,
    ledger_for: Callable[[Dependencies], Ledger],
    *parts: APIRouter,
) -> APIRouter:
    async def never_store(response: Response) -> None:
        response.headers["Cache-Control"] = "no-store"

    router = APIRouter(
        prefix="/api/admin", dependencies=[Depends(require_admin), Depends(never_store)]
    )

    for part in parts:  # behind the same token
        router.include_router(part)

    @router.get("/role")
    async def get_role() -> RoleView:
        """Which role the credential has. The MCP server refuses to run with more than it needs."""
        current = role()
        return RoleView(role=current, can_change=current in ("admin", "console"))

    @router.post("/teams", status_code=201)
    async def create_team(body: TeamCreate, deps: Deps) -> TeamView:
        body.config.allowed_models = _canonical_models(catalog, body.config.allowed_models)
        async with deps.sessions.begin() as session:
            team = await teams.create_team(
                session, actor=actor(), name=body.name, config=body.config
            )
            return TeamView.of(team)

    @router.get("/teams")
    async def list_teams(
        deps: Deps,
        kind: TeamKind = TeamKind.STANDARD,
        limit: Limit = 50,
        offset: Annotated[int, Query(ge=0)] = 0,
    ) -> list[TeamView]:
        query = (
            select(Team)
            .where(Team.kind == kind.value)
            .order_by(Team.created_at.desc(), Team.id)
            .limit(limit)
            .offset(offset)
        )
        async with deps.sessions() as session:
            return [TeamView.of(team) for team in await session.scalars(query)]

    @router.get("/teams/{team_id}")
    async def get_team(team_id: uuid.UUID, deps: Deps) -> TeamView:
        async with deps.sessions() as session:
            return TeamView.of(await teams.get_team(session, team_id))

    @router.patch("/teams/{team_id}")
    async def update_team(team_id: uuid.UUID, body: TeamUpdate, deps: Deps) -> TeamView:
        if body.config.allowed_models is not None:
            body.config.allowed_models = _canonical_models(catalog, body.config.allowed_models)
        async with deps.sessions.begin() as session:
            team = await teams.update_team(
                session,
                team_id,
                actor=actor(),
                expected_version=body.expected_version,
                config=body.config,
                name=body.name,
                active=body.active,
            )
            return TeamView.of(team)

    @router.get("/teams/{team_id}/keys")
    async def list_keys(team_id: uuid.UUID, deps: Deps) -> list[KeyView]:
        async with deps.sessions() as session:
            await teams.get_team(session, team_id)
            rows = await session.scalars(
                select(ApiKey).where(ApiKey.team_id == team_id).order_by(ApiKey.created_at.desc())
            )
            return [KeyView.model_validate(row) for row in rows]

    @router.post("/teams/{team_id}/keys", status_code=201)
    async def issue_key(team_id: uuid.UUID, deps: Deps) -> IssuedKey:
        async with deps.sessions.begin() as session:
            await teams.get_team(session, team_id)
            key, new = await teams.issue_key(session, team_id, actor=actor())
            return IssuedKey(**KeyView.model_validate(key).model_dump(), api_key=new.secret)

    @router.post("/teams/{team_id}/keys/{key_id}/rotate", status_code=201)
    async def rotate_key(
        team_id: uuid.UUID, key_id: uuid.UUID, deps: Deps, body: RotateRequest | None = None
    ) -> IssuedKey:
        overlap = timedelta(seconds=(body or RotateRequest()).overlap_seconds)
        async with deps.sessions.begin() as session:
            key, new = await teams.rotate_key(
                session, team_id, key_id, actor=actor(), overlap=overlap
            )
            return IssuedKey(**KeyView.model_validate(key).model_dump(), api_key=new.secret)

    @router.delete("/teams/{team_id}/keys/{key_id}")
    async def revoke_key(team_id: uuid.UUID, key_id: uuid.UUID, deps: Deps) -> KeyView:
        async with deps.sessions.begin() as session:
            key = await teams.revoke_key(session, team_id, key_id, actor=actor())
            return KeyView.model_validate(key)

    @router.get("/teams/{team_id}/usage")
    async def get_usage(team_id: uuid.UUID, deps: Deps) -> UsageView:
        async with deps.sessions() as session:
            team = await teams.get_team(session, team_id)
        ledger = ledger_for(deps)
        period, seen = ledger.period(), await ledger.totals(team_id)
        left = team.monthly_budget_inr - seen.spent_inr - seen.reserved_inr
        return UsageView(
            period=period.start,
            resets_at=period.resets_at,
            budget_inr=team.monthly_budget_inr,
            remaining_inr=max(left, Decimal(0)),
            token_cap=team.monthly_token_cap,
            **vars(seen),
        )

    @router.get("/teams/{team_id}/ledger")
    async def list_ledger(
        team_id: uuid.UUID, deps: Deps, before_id: int | None = None, limit: Limit = 50
    ) -> list[LedgerView]:
        query = select(UsageEntry).where(UsageEntry.team_id == team_id)
        if before_id is not None:
            query = query.where(UsageEntry.id < before_id)
        async with deps.sessions() as session:
            await teams.get_team(session, team_id)
            rows = await session.scalars(query.order_by(UsageEntry.id.desc()).limit(limit))
            return [LedgerView.model_validate(row) for row in rows]

    @router.get("/teams/{team_id}/cache")
    async def get_cache(
        team_id: uuid.UUID, deps: Deps, days: Annotated[int, Query(ge=1, le=366)] = 7
    ) -> CacheView:
        now = datetime.now(UTC)
        since = now.date() - timedelta(days=days - 1)
        async with deps.sessions() as session:
            team = await teams.get_team(session, team_id)
            lifetime = timedelta(seconds=team.cache_ttl_seconds)
            entries = await session.scalar(
                select(func.count())
                .select_from(CacheEntry)
                .where(
                    CacheEntry.team_id == team_id,
                    CacheEntry.expires_at > now,
                    CacheEntry.created_at > now - lifetime,
                )
            )
            rows = await session.execute(
                select(CacheCount.result, CacheCount.reason, func.sum(CacheCount.count))
                .where(CacheCount.team_id == team_id, CacheCount.day >= since)
                .group_by(CacheCount.result, CacheCount.reason)
                .order_by(CacheCount.result, CacheCount.reason)
            )
            counts: dict[str, dict[str, int]] = {"hit": {}, "miss": {}, "bypass": {}}
            for result, reason, count in rows:
                counts[result][reason] = int(count)
        hits, misses = sum(counts["hit"].values()), sum(counts["miss"].values())
        return CacheView(
            since=since,
            entries=entries or 0,
            hits=hits,
            misses=misses,
            hit_rate=hits / (hits + misses) if hits + misses else None,
            miss_reasons=counts["miss"],
            bypass_reasons=counts["bypass"],
        )

    @router.delete("/teams/{team_id}/cache")
    async def clear_cache(team_id: uuid.UUID, deps: Deps) -> CacheCleared:
        """For when a cached answer turns out to be wrong."""
        async with deps.sessions.begin() as session:
            await teams.get_team(session, team_id)
            removed = await session.scalars(
                delete(CacheEntry).where(CacheEntry.team_id == team_id).returning(CacheEntry.id)
            )
            count = len(removed.all())
            teams.record(session, actor(), "cache.cleared", team_id, removed=count)
            return CacheCleared(removed=count)

    @router.get("/catalog")
    async def get_catalog() -> CatalogView:
        today = datetime.now(UTC).date()
        views = []
        for model in catalog.models:
            rates = catalog.rates(model, today)
            views.append(
                ModelView(
                    id=model.id,
                    provider=model.provider.value,
                    quality_score=model.quality_score,
                    tools=model.tools,
                    input_inr_per_million=rates.price.input_usd_per_million
                    * rates.exchange.usd_inr,
                    output_inr_per_million=rates.price.output_usd_per_million
                    * rates.exchange.usd_inr,
                )
            )
        return CatalogView(pricing_version=catalog.pricing_version, models=views)

    @router.get("/audit")
    async def list_audit(
        deps: Deps,
        team_id: uuid.UUID | None = None,
        before_id: int | None = None,
        limit: Limit = 50,
    ) -> list[AuditView]:
        query = select(AuditEntry).order_by(AuditEntry.id.desc()).limit(limit)
        if team_id is not None:
            query = query.where(AuditEntry.team_id == team_id)
        if before_id is not None:
            query = query.where(AuditEntry.id < before_id)
        async with deps.sessions() as session:
            return [AuditView.model_validate(row) for row in await session.scalars(query)]

    return router
