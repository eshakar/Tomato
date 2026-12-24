"""Spend alert settings and history, for the client dashboard and the console.

A team sets its own thresholds and webhook (apps/control/client.py). The signing secret is made
when a webhook address is first saved and returned only then, or when replaced. An
administrator can see a team's alerts and switch them off, but never sees the secret. The trace
worker does the checking and sending (apps/trace_worker/alerts.py).
"""

import uuid
from datetime import UTC, datetime
from decimal import Decimal
from typing import Annotated, Any
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import distinct_on
from sqlalchemy.ext.asyncio import AsyncSession

from apps.control import teams
from apps.control.sessions import actor as admin_actor
from shared import webhooks
from shared.billing import Period
from shared.config import ControlSettings
from shared.dependencies import Dependencies
from shared.models import SpendAccount, SpendAlert, SpendAlertSettings
from shared.service import get_dependencies

Deps = Annotated[Dependencies, Depends(get_dependencies)]
RECENT = 20
Threshold = Annotated[int, Field(strict=True, ge=1, le=100)]


class ClientAlertSetup(BaseModel):
    thresholds: list[int] = Field(description="Percent of the monthly budget, lowest first")
    webhook_url: str | None
    has_secret: bool
    enabled: bool = Field(description="False when an administrator has switched alerts off")


class ClientAlertUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    thresholds: list[Threshold] = Field(max_length=3)
    webhook_url: str | None = Field(default=None, max_length=webhooks.MAX_URL_LENGTH)

    @field_validator("thresholds")
    @classmethod
    def _different(cls, value: list[int]) -> list[int]:
        if len(set(value)) != len(value):
            raise ValueError("Each threshold can be set only once")
        return sorted(value)


class ClientAlertItem(BaseModel):
    id: uuid.UUID
    threshold: int | None = Field(description="None for a test")
    test: bool
    spent_inr: Decimal
    budget_inr: Decimal
    created_at: datetime
    state: str = Field(description="pending, delivered or failed")
    attempts: int
    last_result: str | None = Field(description="An HTTP status or the kind of failure")
    delivered_at: datetime | None


class ClientAlerts(BaseModel):
    setup: ClientAlertSetup
    recent: list[ClientAlertItem]
    secret: str | None = Field(
        default=None, description="Only when one was just made: it is not shown again"
    )


class ClientAlertSecret(BaseModel):
    secret: str


class AdminAlerts(BaseModel):
    setup: ClientAlertSetup
    recent: list[ClientAlertItem]


class AdminAlertSwitch(BaseModel):
    model_config = ConfigDict(extra="forbid")

    enabled: bool


class BudgetAlerts(BaseModel):
    thresholds: list[int]
    enabled: bool
    latest: ClientAlertItem | None


def _setup(row: SpendAlertSettings | None) -> ClientAlertSetup:
    if row is None:
        return ClientAlertSetup(thresholds=[], webhook_url=None, has_secret=False, enabled=True)
    return ClientAlertSetup(
        thresholds=list(row.thresholds),
        webhook_url=row.webhook_url,
        has_secret=row.signing_secret is not None,
        enabled=row.enabled,
    )


def _item(row: SpendAlert) -> ClientAlertItem:
    return ClientAlertItem.model_validate(row, from_attributes=True)


async def _recent(session: AsyncSession, team_id: uuid.UUID) -> list[ClientAlertItem]:
    rows = await session.scalars(
        select(SpendAlert)
        .where(SpendAlert.team_id == team_id)
        .order_by(SpendAlert.created_at.desc(), SpendAlert.id)
        .limit(RECENT)
    )
    return [_item(row) for row in rows]


async def view(session: AsyncSession, team_id: uuid.UUID) -> ClientAlerts:
    row = await session.get(SpendAlertSettings, team_id)
    return ClientAlerts(setup=_setup(row), recent=await _recent(session, team_id))


async def _row(session: AsyncSession, team_id: uuid.UUID) -> SpendAlertSettings:
    row = await session.get(SpendAlertSettings, team_id, with_for_update=True)
    if row is None:
        row = SpendAlertSettings(team_id=team_id, thresholds=[], enabled=True)
        session.add(row)
    return row


async def save(
    session: AsyncSession,
    team_id: uuid.UUID,
    update: ClientAlertUpdate,
    *,
    actor: str,
    allow_private: bool,
) -> ClientAlerts:
    host = None
    if update.webhook_url is not None:
        try:
            checked = await webhooks.check_address(update.webhook_url, allow_private=allow_private)
        except webhooks.RefusedAddress as refused:
            raise HTTPException(422, str(refused)) from None
        host = checked.host
    row = await _row(session, team_id)
    row.thresholds = update.thresholds
    row.webhook_url = update.webhook_url
    secret = None
    if update.webhook_url is not None and row.signing_secret is None:
        row.signing_secret = secret = webhooks.new_secret()
    # The host only: a path or query may carry the receiver's own token.
    teams.record(session, actor, "alerts.saved", team_id, thresholds=update.thresholds, host=host)
    await session.flush()
    shown = await view(session, team_id)
    return shown.model_copy(update={"secret": secret})


async def replace_secret(session: AsyncSession, team_id: uuid.UUID, *, actor: str) -> str:
    row = await _row(session, team_id)
    row.signing_secret = secret = webhooks.new_secret()
    teams.record(session, actor, "alerts.secret_replaced", team_id)
    return secret


async def queue_test(
    session: AsyncSession,
    team_id: uuid.UUID,
    *,
    actor: str,
    mode: str,
    zone: ZoneInfo,
) -> ClientAlertItem:
    row = await session.get(SpendAlertSettings, team_id)
    if row is None or row.webhook_url is None:
        raise HTTPException(409, "Save a webhook address first")
    if not row.enabled:
        raise HTTPException(409, "Alerts are switched off by your administrator")
    team = await teams.get_team(session, team_id)
    now = datetime.now(UTC)
    period = Period.at(now, zone).start
    account = await session.get(SpendAccount, (team_id, mode, period))
    alert = SpendAlert(
        id=uuid.uuid4(),
        team_id=team_id,
        period=period,
        threshold=None,
        test=True,
        spent_inr=account.spent_inr if account else Decimal(0),
        budget_inr=team.monthly_budget_inr,
        created_at=now,
        next_attempt_at=now,
        state="pending",
        attempts=0,
    )
    session.add(alert)
    teams.record(session, actor, "alerts.test_queued", team_id)
    await session.flush()
    return _item(alert)


async def budget_alerts(
    session: AsyncSession, team_ids: list[uuid.UUID]
) -> dict[uuid.UUID, BudgetAlerts]:
    """For the console's Budgets report: each team's thresholds and latest alert."""
    if not team_ids:
        return {}
    rows = await session.scalars(
        select(SpendAlertSettings).where(SpendAlertSettings.team_id.in_(team_ids))
    )
    found: dict[uuid.UUID, Any] = {row.team_id: row for row in rows}
    latest = await session.scalars(
        select(SpendAlert)
        .where(SpendAlert.team_id.in_(list(found)))
        .order_by(SpendAlert.team_id, SpendAlert.created_at.desc(), SpendAlert.id)
        .ext(distinct_on(SpendAlert.team_id))
    )
    last = {row.team_id: _item(row) for row in latest}
    return {
        team_id: BudgetAlerts(
            thresholds=list(row.thresholds), enabled=row.enabled, latest=last.get(team_id)
        )
        for team_id, row in found.items()
    }


def create_admin_alerts_router(settings: ControlSettings) -> APIRouter:
    router = APIRouter(prefix="/teams/{team_id}/alerts")

    @router.get("")
    async def show_alerts(team_id: uuid.UUID, deps: Deps) -> AdminAlerts:
        async with deps.sessions() as session:
            await teams.get_team(session, team_id)
            shown = await view(session, team_id)
        return AdminAlerts(setup=shown.setup, recent=shown.recent)

    @router.patch("")
    async def switch_alerts(team_id: uuid.UUID, body: AdminAlertSwitch, deps: Deps) -> AdminAlerts:
        """Switches a team's spend alerts off, or on again. Its own settings are kept."""
        async with deps.sessions.begin() as session:
            await teams.get_team(session, team_id)
            row = await _row(session, team_id)
            row.enabled = body.enabled
            teams.record(session, admin_actor(), "alerts.switched", team_id, enabled=body.enabled)
            await session.flush()
            shown = await view(session, team_id)
        return AdminAlerts(setup=shown.setup, recent=shown.recent)

    return router
