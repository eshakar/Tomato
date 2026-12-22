"""A/B experiments on a prompt's versions: start, report, roll back.

The gateway assigns each team or session to a variant (shared/experiments.py), and traces say which
one a request got. This module only starts and ends experiments and reads the results: exposures,
errors and latency from traces, spending from the ledger, outcomes from caller feedback.

Rolling back ends the experiment at once. Every gateway is told, and requests go back to the
prompt's active version. Nothing is deleted, so the report stays readable.
"""

import os
import uuid
from datetime import UTC, datetime
from decimal import Decimal
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Path
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import Float, and_, cast, func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from apps.control import teams
from apps.control.prompts import get_prompt, get_version, refuse_unusable
from apps.control.reports import Percentiles, _percentiles, _read_percentiles
from apps.control.sessions import actor
from apps.control.teams import ConflictError, NotFoundError
from shared.billing import State
from shared.config import ControlSettings
from shared.dependencies import Dependencies
from shared.experiments import ExperimentName, Interval, Split, Variant, difference, wilson
from shared.models import Experiment, Prompt, RequestFeedback, RequestTrace, UsageEntry
from shared.service import get_dependencies
from shared.teams import TeamKind
from shared.traces import Outcome

Deps = Annotated[Dependencies, Depends(get_dependencies)]
Name = Annotated[str, Path(pattern=r"^[a-z][a-z0-9-]{0,62}$")]
FEW = 30  # below this many in a variant, the report says the comparison is not yet meaningful


class ExperimentCreate(Split):
    name: ExperimentName
    note: str = Field(default="", max_length=1000, description="What is being tried, and why")


class RollbackRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    note: str = Field(default="", max_length=1000, description="Why, for other people")


class ExperimentView(BaseModel):
    id: uuid.UUID
    team_id: uuid.UUID
    prompt: str
    name: str
    note: str
    variants: list[Variant] = Field(description="The first is the control")
    status: Literal["running", "rolled_back"]
    started_at: datetime
    started_by: str
    ended_at: datetime | None
    ended_by: str | None
    end_note: str | None
    active_version: int | None = Field(
        description="The prompt's active version now: what every request gets after a rollback"
    )


class Rate(BaseModel):
    rate: float
    low: float = Field(description="95% interval")
    high: float


class Feedback(BaseModel):
    reports: int
    successes: int
    failures: int
    success_rate: Rate | None
    scores: int
    mean_score: float | None


class Compared(BaseModel):
    """This variant minus the control. An interval that includes 0 shows no clear difference."""

    success_rate: Rate | None
    error_rate: Rate | None


class VariantReport(BaseModel):
    name: str
    version: int
    weight: int
    requests: int = Field(description="Exposures: requests this variant answered or refused")
    units: int = Field(description="Distinct teams or sessions among them")
    ok: int
    failed: int
    refused: int
    cancelled: int
    error_rate: Rate | None = Field(description="failed / (ok + failed)")
    total_ms: Percentiles = Field(description="Requests that ended ok")
    first_token_ms: Percentiles = Field(description="Streams that ended ok")
    cache_hits: int
    finish_reasons: dict[str, int]
    cut_off: int = Field(description="Answers that stopped at the output limit")
    model_refusals: int
    repairs_failed: int = Field(description="Structured answers that stayed invalid")
    spend_inr: Decimal = Field(description="From the ledger")
    estimated_inr: Decimal = Field(description="Part of spend_inr no provider confirmed")
    spend_tokens: int
    cost_per_request_inr: Decimal | None
    cost_per_success_inr: Decimal | None = Field(description="Spend / successes reported")
    feedback: Feedback
    compared_with_control: Compared | None


class ExperimentReport(BaseModel):
    experiment: ExperimentView
    start: datetime
    end: datetime
    provider_mode: str
    variants: list[VariantReport]
    notes: list[str]


def _rate(found: Interval | None) -> Rate | None:
    return Rate(rate=found.rate, low=found.low, high=found.high) if found else None


def _view(experiment: Experiment, prompt: Prompt) -> ExperimentView:
    return ExperimentView(
        id=experiment.id,
        team_id=experiment.team_id,
        prompt=prompt.name,
        name=experiment.name,
        note=experiment.note,
        variants=Split.model_validate({"variants": experiment.variants}).variants,
        status=experiment.status,
        started_at=experiment.started_at,
        started_by=experiment.started_by,
        ended_at=experiment.ended_at,
        ended_by=experiment.ended_by,
        end_note=experiment.end_note,
        active_version=prompt.active_version,
    )


async def start(
    session: AsyncSession, team_id: uuid.UUID, name: str, body: ExperimentCreate, *, actor: str
) -> tuple[Experiment, Prompt]:
    team = await teams.get_team(session, team_id)
    if team.kind == TeamKind.EVAL_RUN.value:
        raise HTTPException(
            422, "An eval run's team measures exact versions; it has no experiments"
        )
    prompt = await get_prompt(session, team_id, name, lock=True)
    if prompt.active_version is None:
        raise ConflictError("Promote a version first: a rollback needs a version to go back to")
    for variant in body.variants:
        await get_version(session, prompt, variant.version)
    refuse_unusable(body.note)
    running = await session.scalar(
        select(Experiment.name).where(
            Experiment.prompt_id == prompt.id, Experiment.status == "running"
        )
    )
    if running:
        raise ConflictError(f"The experiment {running} is still running on this prompt")
    taken = select(Experiment.id).where(
        Experiment.prompt_id == prompt.id, Experiment.name == body.name
    )
    if await session.scalar(taken):
        raise ConflictError("This prompt already had an experiment with that name")
    experiment = Experiment(
        team_id=team_id,
        prompt_id=prompt.id,
        name=body.name,
        note=body.note,
        salt=os.urandom(16),
        variants=[variant.model_dump() for variant in body.variants],
        status="running",
        started_by=actor,
    )
    session.add(experiment)
    teams.record(
        session,
        actor,
        "experiment.started",
        team_id,
        prompt=prompt.name,
        experiment=body.name,
        variants=experiment.variants,
    )
    try:
        await session.flush()
    except IntegrityError:  # two starts at once: the unique index lets one through
        raise ConflictError("Another experiment started on this prompt just now") from None
    await session.refresh(experiment)
    return experiment, prompt


async def get_experiment(
    session: AsyncSession, team_id: uuid.UUID, name: str, experiment_id: uuid.UUID
) -> tuple[Experiment, Prompt]:
    prompt = await get_prompt(session, team_id, name)
    experiment = await session.get(Experiment, experiment_id)
    if experiment is None or experiment.prompt_id != prompt.id:
        raise NotFoundError("Experiment not found")
    return experiment, prompt


async def roll_back(
    session: AsyncSession,
    team_id: uuid.UUID,
    name: str,
    experiment_id: uuid.UUID,
    note: str,
    *,
    actor: str,
) -> tuple[Experiment, Prompt]:
    experiment, prompt = await get_experiment(session, team_id, name, experiment_id)
    await session.refresh(experiment, with_for_update=True)
    if experiment.status != "running":
        raise ConflictError("This experiment has already ended")
    refuse_unusable(note)
    experiment.status = "rolled_back"
    experiment.ended_at = datetime.now(UTC)
    experiment.ended_by = actor
    experiment.end_note = note
    teams.record(
        session,
        actor,
        "experiment.rolled_back",
        team_id,
        prompt=prompt.name,
        experiment=experiment.name,
        back_to=prompt.active_version,
    )
    await session.flush()
    return experiment, prompt


async def report(
    session: AsyncSession, experiment: Experiment, prompt: Prompt, mode: str
) -> ExperimentReport:
    view = _view(experiment, prompt)
    end = experiment.ended_at or datetime.now(UTC)
    mine = and_(RequestTrace.experiment_id == experiment.id, RequestTrace.provider_mode == mode)
    outcome = RequestTrace.outcome
    ok = outcome == Outcome.OK.value
    traces = (
        await session.execute(
            select(
                RequestTrace.variant,
                func.count().label("requests"),
                func.count(func.distinct(RequestTrace.experiment_unit)).label("units"),
                func.count().filter(ok).label("ok"),
                func.count().filter(outcome == Outcome.FAILED.value).label("failed"),
                func.count().filter(outcome == Outcome.REFUSED.value).label("refused"),
                func.count().filter(outcome == Outcome.CANCELLED.value).label("cancelled"),
                func.count().filter(RequestTrace.cache_result == "hit").label("cache_hits"),
                func.count().filter(RequestTrace.finish_reason == "length").label("cut_off"),
                func.count().filter(RequestTrace.model_refusal).label("model_refusals"),
                func.count().filter(RequestTrace.repair == "failed").label("repairs_failed"),
                *_percentiles("total", RequestTrace.total_ms, ok),
                *_percentiles("first", RequestTrace.first_token_ms, ok),
            )
            .where(mine)
            .group_by(RequestTrace.variant)
        )
    ).mappings()
    by_variant: dict[str, Any] = {row["variant"]: row for row in traces}
    reasons: dict[str, dict[str, int]] = {}
    for which, reason, count in await session.execute(
        select(RequestTrace.variant, RequestTrace.finish_reason, func.count())
        .where(mine, RequestTrace.finish_reason.is_not(None))
        .group_by(RequestTrace.variant, RequestTrace.finish_reason)
    ):
        reasons.setdefault(str(which), {})[str(reason)] = count
    charged = UsageEntry.entry.in_([State.SETTLED.value, State.ESTIMATED.value])
    estimated = UsageEntry.entry == State.ESTIMATED.value
    spend = func.sum(UsageEntry.spend_inr)
    costs = {
        row.variant: row
        for row in await session.execute(
            select(
                RequestTrace.variant,
                spend.label("spend"),
                func.coalesce(spend.filter(estimated), 0).label("estimated"),
                func.sum(UsageEntry.spend_tokens).label("tokens"),
            )
            .join(
                UsageEntry,
                and_(
                    UsageEntry.request_id == RequestTrace.request_id,
                    UsageEntry.team_id == RequestTrace.team_id,
                    UsageEntry.provider_mode == RequestTrace.provider_mode,
                ),
            )
            .where(mine, charged)
            .group_by(RequestTrace.variant)
        )
    }
    success = RequestFeedback.outcome == "success"
    feedback = {
        row.variant: row
        for row in await session.execute(
            select(
                RequestFeedback.variant,
                func.count().label("reports"),
                func.count().filter(success).label("successes"),
                func.count(RequestFeedback.score).label("scores"),
                func.avg(cast(RequestFeedback.score, Float)).label("mean_score"),
            )
            .join(RequestTrace, RequestTrace.request_id == RequestFeedback.request_id)
            .where(RequestFeedback.experiment_id == experiment.id, mine)
            # A report counts only for the team whose request it was.
            .where(RequestFeedback.team_id == RequestTrace.team_id)
            .group_by(RequestFeedback.variant)
        )
    }

    def counts(name: str) -> dict[str, Any]:
        row = by_variant.get(name)
        names = ("requests", "units", "ok", "failed", "refused", "cancelled", "cache_hits")
        extra = ("cut_off", "model_refusals", "repairs_failed")
        return {key: row[key] if row else 0 for key in names + extra}

    variants, base = [], None
    for variant in view.variants:
        seen = counts(variant.name)
        row = by_variant.get(variant.name)
        cost = costs.get(variant.name)
        said = feedback.get(variant.name)
        spent = Decimal(cost.spend) if cost and cost.spend is not None else Decimal(0)
        successes = said.successes if said else 0
        reports = said.reports if said else 0
        judged = seen["ok"] + seen["failed"]
        current = {
            "errors": (seen["failed"], judged),
            "successes": (successes, reports),
        }
        compared = None
        if base is None:
            base = current
        else:
            compared = Compared(
                success_rate=_rate(difference(*current["successes"], *base["successes"])),
                error_rate=_rate(difference(*current["errors"], *base["errors"])),
            )
        variants.append(
            VariantReport(
                name=variant.name,
                version=variant.version,
                weight=variant.weight,
                **seen,
                error_rate=_rate(wilson(seen["failed"], judged)),
                total_ms=_read_percentiles("total", row)
                if row
                else Percentiles(count=0, p50=None, p95=None),
                first_token_ms=_read_percentiles("first", row)
                if row
                else Percentiles(count=0, p50=None, p95=None),
                finish_reasons=reasons.get(variant.name, {}),
                spend_inr=spent,
                estimated_inr=Decimal(cost.estimated) if cost else Decimal(0),
                spend_tokens=int(cost.tokens or 0) if cost else 0,
                cost_per_request_inr=spent / seen["requests"] if seen["requests"] else None,
                cost_per_success_inr=spent / successes if successes else None,
                feedback=Feedback(
                    reports=reports,
                    successes=successes,
                    failures=reports - successes,
                    success_rate=_rate(wilson(successes, reports)),
                    scores=said.scores if said else 0,
                    mean_score=said.mean_score if said else None,
                ),
                compared_with_control=compared,
            )
        )
    notes = [
        "Exposures come from request traces, which arrive within seconds and are kept for the "
        "trace retention period. A trace lost in an outage is missing here, with its cost.",
        "Spending is from the ledger, for requests whose trace names this experiment.",
    ]
    if few := [v.name for v in variants if v.feedback.reports < FEW]:
        notes.append(
            f"Fewer than {FEW} feedback reports for {', '.join(few)}: too few to compare outcomes."
        )
    return ExperimentReport(
        experiment=view,
        start=experiment.started_at,
        end=end,
        provider_mode=mode,
        variants=variants,
        notes=notes,
    )


def create_experiments_router(settings: ControlSettings) -> APIRouter:
    router = APIRouter(prefix="/teams/{team_id}/prompts/{name}/experiments")
    mode = settings.provider_mode.value

    @router.post("", status_code=201)
    async def start_experiment(
        team_id: uuid.UUID, name: Name, body: ExperimentCreate, deps: Deps
    ) -> ExperimentView:
        """Starts at once. Requests that name this prompt without a version are split from now."""
        async with deps.sessions.begin() as session:
            experiment, prompt = await start(session, team_id, name, body, actor=actor())
            return _view(experiment, prompt)

    @router.get("")
    async def list_experiments(team_id: uuid.UUID, name: Name, deps: Deps) -> list[ExperimentView]:
        """Newest first, at most 100."""
        async with deps.sessions() as session:
            prompt = await get_prompt(session, team_id, name)
            rows = await session.scalars(
                select(Experiment)
                .where(Experiment.prompt_id == prompt.id)
                .order_by(Experiment.started_at.desc(), Experiment.id)
                .limit(100)
            )
            return [_view(row, prompt) for row in rows]

    @router.get("/{experiment_id}")
    async def show_experiment(
        team_id: uuid.UUID, name: Name, experiment_id: uuid.UUID, deps: Deps
    ) -> ExperimentView:
        async with deps.sessions() as session:
            return _view(*await get_experiment(session, team_id, name, experiment_id))

    @router.get("/{experiment_id}/report")
    async def experiment_report(
        team_id: uuid.UUID, name: Name, experiment_id: uuid.UUID, deps: Deps
    ) -> ExperimentReport:
        """Each variant's exposures, errors, latency, cost and reported outcomes."""
        async with deps.sessions() as session:
            experiment, prompt = await get_experiment(session, team_id, name, experiment_id)
            return await report(session, experiment, prompt, mode)

    @router.post("/{experiment_id}/rollback")
    async def roll_back_experiment(
        team_id: uuid.UUID,
        name: Name,
        experiment_id: uuid.UUID,
        body: RollbackRequest,
        deps: Deps,
    ) -> ExperimentView:
        """Ends the experiment now. Every request goes back to the prompt's active version."""
        async with deps.sessions.begin() as session:
            experiment, prompt = await roll_back(
                session, team_id, name, experiment_id, body.note, actor=actor()
            )
            return _view(experiment, prompt)

    return router
