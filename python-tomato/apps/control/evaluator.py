"""The two evaluator hooks. Registered only when TOMATO_EVAL_ENABLED=true, so otherwise 404.

They need no session, by contract. Abuse is bounded without changing that contract: each team
expires, and one deployment creates a limited number per hour.
"""

import json
import uuid
from datetime import UTC, datetime, timedelta
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel, ConfigDict, ValidationError
from sqlalchemy import func, select

from apps.control import teams
from shared.config import ControlSettings
from shared.dependencies import Dependencies
from shared.models import Team
from shared.providers import ProviderName
from shared.service import get_dependencies
from shared.teams import BlockedTopics, BudgetInr, Rpm, TeamConfig, TeamKind

ACTOR = "evaluator-hook"
MAX_BODY_BYTES = 64 * 1024


class EvalTeamRequest(BaseModel):
    """Any subset. null counts as omitted, and unknown fields are ignored."""

    model_config = ConfigDict(extra="ignore")
    rpm: Rpm | None = None
    budget_inr: BudgetInr | None = None
    blocked_topics: BlockedTopics | None = None

    def to_config(self) -> TeamConfig:
        requested = {
            "rpm": self.rpm,
            "monthly_budget_inr": self.budget_inr,
            "blocked_topics": self.blocked_topics,
        }
        # "is not None", never truthiness: an explicit zero must stay zero.
        return TeamConfig.model_validate({k: v for k, v in requested.items() if v is not None})


class EvalTeamResponse(BaseModel):
    api_key: str


class EvalProvidersResponse(BaseModel):
    providers: list[ProviderName]


async def parse_body(request: Request) -> EvalTeamRequest:
    """Reads the raw body so a missing one, or a missing Content-Type, is still accepted."""
    raw = b""
    async for chunk in request.stream():
        raw += chunk
        if len(raw) > MAX_BODY_BYTES:
            raise HTTPException(413, "Request body is too large")
    try:
        return EvalTeamRequest.model_validate(json.loads(raw) if raw.strip() else {})
    except ValidationError as error:
        detail = error.errors(include_url=False, include_context=False, include_input=False)
        raise HTTPException(422, detail) from None
    except ValueError:
        raise HTTPException(400, "Request body is not valid JSON") from None


def create_evaluator_router(settings: ControlSettings) -> APIRouter:
    router = APIRouter(prefix="/api/eval")
    lifetime = timedelta(hours=settings.eval_team_ttl_hours)

    @router.post("/team")
    async def create_eval_team(
        body: Annotated[EvalTeamRequest, Depends(parse_body)],
        deps: Annotated[Dependencies, Depends(get_dependencies)],
        response: Response,
    ) -> EvalTeamResponse:
        now = datetime.now(UTC)
        async with deps.sessions.begin() as session:
            # Not locked: simultaneous calls may overshoot slightly, which is fine for a guard.
            recent = await session.scalar(
                select(func.count())
                .select_from(Team)
                .where(
                    Team.kind == TeamKind.EVALUATOR.value,
                    Team.created_at > now - timedelta(hours=1),
                )
            )
            if (recent or 0) >= settings.eval_max_teams_per_hour:
                raise HTTPException(
                    429, "Too many evaluator teams in the last hour", headers={"Retry-After": "60"}
                )
            team = await teams.create_team(
                session,
                actor=ACTOR,
                name=f"evaluator-{uuid.uuid4().hex[:8]}",
                config=body.to_config(),
                kind=TeamKind.EVALUATOR,
                expires_at=now + lifetime,
            )
            _, new = await teams.issue_key(session, team.id, actor=ACTOR)
        response.headers["Cache-Control"] = "no-store"
        return EvalTeamResponse(api_key=new.secret)

    @router.get("/providers")
    async def list_providers() -> EvalProvidersResponse:
        return EvalProvidersResponse(providers=list(ProviderName))

    return router
