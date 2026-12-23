"""/api/client/*: the client dashboard, where a team sees its own usage and nothing else.

A team signs in with one of its API keys. The key is checked once and never kept: the browser
gets a random session token in an HttpOnly cookie, stored here only as a hash. Every route is
read-only and scoped to the session's team. The session ends when it expires, when its key is
revoked or when the team is deactivated.

Spending comes from the ledger. Latency, errors and cache figures come from traces, which hold
no message text. The figures are the console's own report queries, run for one team.
"""

import hashlib
import secrets
import uuid
from collections.abc import Awaitable, Callable
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Annotated, Any
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from fastapi.routing import APIRoute
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field
from sqlalchemy import and_, delete, func, or_, select

from apps.control.reports import (
    MAX_RANGE,
    SeriesView,
    SummaryView,
    TracePage,
    Window,
    create_reports_router,
)
from shared.billing import Ledger, State
from shared.catalog import Catalog
from shared.config import DEPLOYED, ControlSettings
from shared.dependencies import Dependencies
from shared.keys import KEY_MARKER, MAX_KEY_LENGTH, hash_key
from shared.models import ApiKey, ClientSession, Team, UsageEntry
from shared.service import get_dependencies
from shared.teams import TeamKind

Deps = Annotated[Dependencies, Depends(get_dependencies)]
COOKIE = "tomato_client"
PATH = "/api/client"
LIFETIME = timedelta(hours=12)
# Other sites cannot add this header without a CORS permission that this API never gives.
CLIENT_HEADER = "X-Tomato-Client"


class ClientSignIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    api_key: str = Field(min_length=1, max_length=MAX_KEY_LENGTH)


class ClientView(BaseModel):
    team_name: str
    key_prefix: str = Field(description="The key this session signed in with")
    expires_at: datetime


class Signed(BaseModel):
    """The session's team and key, as checked on this request."""

    team_id: uuid.UUID
    team_name: str
    key_id: uuid.UUID
    key_prefix: str
    expires_at: datetime
    budget_inr: Decimal
    token_cap: int | None
    rpm: int


class ClientUsage(BaseModel):
    """This month, from the ledger. `reserved` is held for calls still in progress."""

    period: date
    resets_at: datetime
    budget_inr: Decimal
    spent_inr: Decimal
    reserved_inr: Decimal
    remaining_inr: Decimal
    token_cap: int | None
    spent_tokens: int
    reserved_tokens: int
    rpm: int


class DaySpend(BaseModel):
    day: date
    spend_inr: Decimal
    calls: int


class ModelSpend(BaseModel):
    model: str
    spend_inr: Decimal
    tokens: int
    calls: int


class ClientSpend(BaseModel):
    start: datetime
    end: datetime
    total_inr: Decimal
    days: list[DaySpend] = Field(description="Every day in the range, in the billing time zone")
    models: list[ModelSpend]


class ClientKey(BaseModel):
    prefix: str
    created_at: datetime
    revoked_at: datetime | None
    this_session: bool


def _token_hash(token: str) -> bytes:
    return hashlib.sha256(token.encode("utf-8", "replace")).digest()


def _from_dashboard(request: Request) -> None:
    if CLIENT_HEADER not in request.headers:
        raise HTTPException(403, f"Browser requests need the {CLIENT_HEADER} header")


def _key_works(now: datetime) -> Any:
    return or_(ApiKey.revoked_at.is_(None), ApiKey.revoked_at > now)


def create_client_router(settings: ControlSettings, catalog: Catalog) -> APIRouter:
    router = APIRouter(prefix=PATH)
    deployed = settings.env in DEPLOYED
    mode = settings.provider_mode.value
    zone = ZoneInfo(settings.billing_timezone)
    # The console's report queries, run below for the session's team only.
    reports = {
        route.name: route.endpoint
        for route in create_reports_router(settings, catalog).routes
        if isinstance(route, APIRoute)
    }
    summary: Callable[..., Awaitable[SummaryView]] = reports["get_summary"]
    series: Callable[..., Awaitable[SeriesView]] = reports["get_series"]
    traces: Callable[..., Awaitable[TracePage]] = reports["list_traces"]

    async def signed(request: Request, response: Response, deps: Deps) -> Signed:
        response.headers["Cache-Control"] = "no-store"
        token = request.cookies.get(COOKIE)
        now = datetime.now(UTC)
        found = None
        if token and len(token) <= 100:
            query = (
                select(ClientSession, Team, ApiKey)
                .join(Team, Team.id == ClientSession.team_id)
                .join(ApiKey, ApiKey.id == ClientSession.key_id)
                .where(
                    ClientSession.token_hash == _token_hash(token),
                    ClientSession.expires_at > now,
                    Team.active.is_(True),
                    _key_works(now),
                )
            )
            async with deps.sessions() as session:
                found = (await session.execute(query)).one_or_none()
        if found is None:
            raise HTTPException(401, "Sign in with one of your team's API keys")
        client, team, key = found
        return Signed(
            team_id=team.id,
            team_name=team.name,
            key_id=key.id,
            key_prefix=key.prefix,
            expires_at=client.expires_at,
            budget_inr=team.monthly_budget_inr,
            token_cap=team.monthly_token_cap,
            rpm=team.rpm,
        )

    Client = Annotated[Signed, Depends(signed)]

    def window(
        start: Annotated[
            AwareDatetime | None, Query(alias="from", description="Default: 7 days before `to`")
        ] = None,
        end: Annotated[
            AwareDatetime | None, Query(alias="to", description="Not included. Default: now")
        ] = None,
    ) -> tuple[datetime, datetime]:
        end = end or datetime.now(UTC)
        try:
            start = start or end - timedelta(days=7)
            too_long = end - start > MAX_RANGE
        except OverflowError:
            raise HTTPException(422, "The dates are out of range") from None
        if start >= end:
            raise HTTPException(422, "`from` must be before `to`")
        if too_long:
            raise HTTPException(422, f"The range can be at most {MAX_RANGE.days} days")
        return start, end

    Range = Annotated[tuple[datetime, datetime], Depends(window)]

    @router.post("/session")
    async def sign_in(
        body: ClientSignIn, request: Request, response: Response, deps: Deps
    ) -> ClientView:
        """Checks the key once, and keeps only a read-only session in an HttpOnly cookie."""
        _from_dashboard(request)
        response.headers["Cache-Control"] = "no-store"
        now = datetime.now(UTC)
        found = None
        if body.api_key.startswith(KEY_MARKER):
            query = (
                select(ApiKey, Team)
                .join(Team, Team.id == ApiKey.team_id)
                .where(
                    ApiKey.key_hash == hash_key(body.api_key),
                    _key_works(now),
                    Team.active.is_(True),
                    Team.kind == TeamKind.STANDARD.value,
                )
            )
            async with deps.sessions() as session:
                found = (await session.execute(query)).one_or_none()
        if found is None:
            raise HTTPException(401, "That key is not valid, or it has been revoked")
        key, team = found
        token = secrets.token_urlsafe(32)
        expires = now + LIFETIME
        async with deps.sessions.begin() as session:
            await session.execute(delete(ClientSession).where(ClientSession.expires_at <= now))
            session.add(
                ClientSession(
                    token_hash=_token_hash(token),
                    team_id=team.id,
                    key_id=key.id,
                    expires_at=expires,
                )
            )
        response.set_cookie(
            COOKIE,
            token,
            max_age=int(LIFETIME.total_seconds()),
            path=PATH,
            httponly=True,
            samesite="strict",
            secure=deployed or request.headers.get("x-forwarded-proto") == "https",
        )
        return ClientView(team_name=team.name, key_prefix=key.prefix, expires_at=expires)

    @router.get("/session")
    async def who(request: Request, response: Response, deps: Deps) -> ClientView | None:
        """null when no team is signed in on this browser."""
        try:
            me = await signed(request, response, deps)
        except HTTPException:
            return None
        return ClientView(
            team_name=me.team_name, key_prefix=me.key_prefix, expires_at=me.expires_at
        )

    @router.delete("/session", status_code=204)
    async def sign_out(request: Request, response: Response, deps: Deps) -> None:
        _from_dashboard(request)
        if token := request.cookies.get(COOKIE):
            async with deps.sessions.begin() as session:
                await session.execute(
                    delete(ClientSession).where(ClientSession.token_hash == _token_hash(token))
                )
        response.delete_cookie(COOKIE, path=PATH, httponly=True, samesite="strict")

    @router.get("/usage")
    async def usage(me: Client, deps: Deps) -> ClientUsage:
        ledger = Ledger(
            deps.engine,
            mode=settings.provider_mode,
            zone=settings.billing_timezone,
            evaluator_budget_inr=settings.eval_monthly_budget_inr,
            pending_seconds=0,  # the gateway reconciles; this service only reads
        )
        period, seen = ledger.period(), await ledger.totals(me.team_id)
        left = me.budget_inr - seen.spent_inr - seen.reserved_inr
        return ClientUsage(
            period=period.start,
            resets_at=period.resets_at,
            budget_inr=me.budget_inr,
            remaining_inr=max(left, Decimal(0)),
            token_cap=me.token_cap,
            rpm=me.rpm,
            **vars(seen),
        )

    @router.get("/summary")
    async def get_summary(me: Client, deps: Deps, when: Range) -> SummaryView:
        return await summary(deps, Window(start=when[0], end=when[1], team_id=me.team_id))

    @router.get("/series")
    async def get_series(me: Client, deps: Deps, when: Range) -> SeriesView:
        return await series(deps, Window(start=when[0], end=when[1], team_id=me.team_id), None)

    @router.get("/requests")
    async def get_requests(
        me: Client,
        deps: Deps,
        when: Range,
        cursor: Annotated[str | None, Query(max_length=64)] = None,
        limit: Annotated[int, Query(ge=1, le=100)] = 25,
    ) -> TracePage:
        """Newest first. Times, models, outcomes, tokens and cost: never any text."""
        found: TracePage = await traces(
            deps,
            Window(start=when[0], end=when[1], team_id=me.team_id),
            outcome=None,
            error_code=None,
            provider=None,
            model=None,
            cache_result=None,
            fallback=None,
            agent_run_id=None,
            cursor=cursor,
            limit=limit,
        )
        return found

    @router.get("/spend")
    async def get_spend(me: Client, deps: Deps, when: Range) -> ClientSpend:
        """From the ledger: each day in the billing time zone, and each model."""
        start, end = when
        charged = and_(
            UsageEntry.team_id == me.team_id,
            UsageEntry.provider_mode == mode,
            UsageEntry.at >= start,
            UsageEntry.at < end,
            UsageEntry.entry.in_([State.SETTLED.value, State.ESTIMATED.value]),
        )
        day = func.date(func.timezone(settings.billing_timezone, UsageEntry.at)).label("day")
        spend = func.sum(UsageEntry.spend_inr)
        by_day = select(day, spend, func.count()).where(charged).group_by(day)
        by_model = (
            select(UsageEntry.model, spend, func.sum(UsageEntry.spend_tokens), func.count())
            .where(charged)
            .group_by(UsageEntry.model)
            .order_by(spend.desc(), UsageEntry.model)
        )
        async with deps.sessions() as session:
            days = {row[0]: (row[1], row[2]) for row in await session.execute(by_day)}
            models = [
                ModelSpend(model=row[0], spend_inr=row[1], tokens=row[2], calls=row[3])
                for row in await session.execute(by_model)
            ]
        listed, moment = [], start.astimezone(zone).date()
        while moment <= (end - timedelta(microseconds=1)).astimezone(zone).date():
            inr, calls = days.get(moment, (Decimal(0), 0))
            listed.append(DaySpend(day=moment, spend_inr=inr, calls=calls))
            moment += timedelta(days=1)
        return ClientSpend(
            start=start,
            end=end,
            total_inr=sum((d.spend_inr for d in listed), Decimal(0)),
            days=listed,
            models=models,
        )

    @router.get("/keys")
    async def keys(me: Client, deps: Deps) -> list[ClientKey]:
        """Prefixes only. A key's secret is shown once, when an administrator issues it."""
        async with deps.sessions() as session:
            rows = await session.scalars(
                select(ApiKey)
                .where(ApiKey.team_id == me.team_id)
                .order_by(ApiKey.created_at.desc(), ApiKey.id)
            )
            return [
                ClientKey(
                    prefix=key.prefix,
                    created_at=key.created_at,
                    revoked_at=key.revoked_at,
                    this_session=key.id == me.key_id,
                )
                for key in rows
            ]

    return router
