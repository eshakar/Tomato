"""Labelled datasets, and eval runs for the eval worker to carry out.

A run compares prompt versions and models on every case of one dataset version. This module queues
runs and reports on them. It never calls a model itself.
"""

import csv
import io
import json
import uuid
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path as FilePath
from typing import Annotated, Any, Literal, Self

from fastapi import APIRouter, HTTPException, Query, Response
from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy import func, insert, select
from sqlalchemy.ext.asyncio import AsyncSession

from apps.control import prompts, teams
from apps.control.prompts import Deps, Limit, Strict, refuse_unusable, strings_in
from apps.control.sessions import actor
from apps.control.teams import ConflictError, NotFoundError
from shared.catalog import Catalog
from shared.config import ControlSettings, ProviderMode
from shared.evals import OPEN_RUNS, CaseStatus, RunStatus, normalise
from shared.models import (
    EvalCase,
    EvalDataset,
    EvalResult,
    EvalRun,
    Prompt,
    UsageEntry,
)
from shared.prompts import PromptContent, PromptError, PromptName, Value, VariableName
from shared.teams import BudgetInr, ModelName

EXAMPLES = FilePath(__file__).with_name("examples") / "refunds.json"
Label = Annotated[str, Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9 _-]{0,63}$")]
CaseId = Annotated[str, Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")]
Version = Annotated[int, Field(ge=1, le=2**31 - 1)]


class CaseBody(Strict):
    id: CaseId
    variables: dict[VariableName, Value] = Field(default={}, max_length=50)
    expected: str


class DatasetCreate(Strict):
    """Saving under a name that exists adds its next version. Older versions never change."""

    name: PromptName
    labels: list[Label] = Field(min_length=2, max_length=50)
    cases: list[CaseBody] = Field(min_length=1, max_length=500)
    note: str = Field(default="", max_length=1000)

    @model_validator(mode="after")
    def _is_consistent(self) -> Self:
        if len({normalise(label) for label in self.labels}) != len(self.labels):
            raise ValueError("labels must differ in more than capital letters")
        if len({case.id for case in self.cases}) != len(self.cases):
            raise ValueError("every case needs its own id")
        if wrong := [case.id for case in self.cases if case.expected not in self.labels]:
            raise ValueError(f"expected is not one of the labels in: {', '.join(wrong[:10])}")
        return self


class DatasetView(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    team_id: uuid.UUID
    name: str
    version: int
    labels: list[str]
    note: str
    created_at: datetime


class DatasetDetail(DatasetView):
    cases: list[CaseBody]


class RunPlan(Strict):
    prompt: PromptName
    prompt_versions: list[Version] = Field(min_length=1, max_length=4)
    models: list[ModelName] = Field(min_length=1, max_length=4)
    dataset: PromptName
    dataset_version: Version | None = Field(default=None, description="null: the newest")
    # Reasoning counts too, so this leaves room for it even though the answer is one word.
    max_output_tokens: int = Field(default=1024, ge=16, le=16_384)

    @model_validator(mode="after")
    def _compares_different_things(self) -> Self:
        if len(set(self.prompt_versions)) != len(self.prompt_versions):
            raise ValueError("prompt_versions has a duplicate")
        return self


class RunCreate(RunPlan):
    # Has to match the platform, so nobody starts paid calls thinking they are fixtures.
    provider_mode: ProviderMode
    budget_inr: BudgetInr | None = Field(
        default=None, description="The most this run may spend. Required for real providers"
    )
    idempotency_key: str | None = Field(
        default=None, pattern=r"^[\x21-\x7e]{1,100}$", description="Repeating it starts nothing new"
    )


class CellEstimate(BaseModel):
    prompt_version: int
    model: str
    most_input_tokens: int
    most_output_tokens: int
    maximum_inr: Decimal


class Estimate(BaseModel):
    """An upper bound for trying every case once. Real costs are usually far lower, and retries
    add to them, but a run can never spend more than its budget."""

    provider_mode: ProviderMode
    calls: int
    maximum_inr: Decimal
    pricing_version: str
    cells: list[CellEstimate]


class Cell(BaseModel):
    """One prompt version on one model."""

    prompt_version: int
    model: str
    cases: int
    answered: int
    failed: int
    skipped: int
    pending: int
    coverage: float = Field(description="Answered cases, out of all cases")
    correct: int
    unknown_label: int = Field(description="Answered, but not with one of the labels")
    # Out of all cases, so a failed case counts as wrong. null until the run has finished.
    accuracy: float | None
    latency_ms_p50: float | None = Field(description="Of answered cases")
    latency_ms_p95: float | None
    input_tokens: int
    output_tokens: int
    cost_inr: Decimal = Field(description="From the ledger, with failed tries included")


class RunView(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    team_id: uuid.UUID
    status: RunStatus
    cancel_requested: bool
    problem: str | None
    provider_mode: ProviderMode = Field(description="fixture: the results say nothing real")
    prompt: str
    prompt_versions: list[int]
    models: list[str]
    dataset: str
    dataset_version: int
    max_output_tokens: int
    budget_inr: Decimal
    estimate: Estimate
    created_at: datetime
    started_at: datetime | None
    finished_at: datetime | None
    identity_team_id: uuid.UUID | None = Field(description="The temporary team that pays")
    starts: int = Field(description="More than 1: a worker stopped and another carried on")


class RunDetail(RunView):
    cases_done: int
    cases_total: int
    cost_inr: Decimal
    reserved_inr: Decimal = Field(description="Held for calls whose usage is not known yet")
    cells: list[Cell]


class ResultView(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    prompt_version: int
    model: str
    case_id: str
    expected: str
    actual: str | None
    correct: bool
    status: CaseStatus
    reply: str | None
    error_code: str | None
    tries: int
    latency_ms: int | None
    input_tokens: int | None
    output_tokens: int | None
    request_ids: list[str]
    finished_at: datetime | None


class ExamplesView(BaseModel):
    prompt: str
    versions: list[int]
    active_version: int | None
    dataset: str
    dataset_version: int
    cases: int


async def add_dataset(
    session: AsyncSession, team_id: uuid.UUID, body: DatasetCreate, *, actor: str
) -> EvalDataset:
    await teams.get_team(session, team_id, lock=True)  # so two saves cannot take one number
    refuse_unusable(body.note, *strings_in([case.variables for case in body.cases]))
    last = await session.scalar(
        select(func.max(EvalDataset.version)).where(
            EvalDataset.team_id == team_id, EvalDataset.name == body.name
        )
    )
    dataset = EvalDataset(
        team_id=team_id,
        name=body.name,
        version=(last or 0) + 1,
        labels=body.labels,
        note=body.note,
    )
    session.add(dataset)
    await session.flush()
    cases = [
        {
            "dataset_id": dataset.id,
            "case_id": case.id,
            "variables": case.variables,
            "expected": case.expected,
        }
        for case in body.cases
    ]
    await session.execute(insert(EvalCase), cases)
    teams.record(
        session,
        actor,
        "dataset.version_created",
        team_id,
        dataset=body.name,
        version=dataset.version,
        cases=len(cases),
    )
    return dataset


async def _get_dataset(
    session: AsyncSession, team_id: uuid.UUID, name: str, version: int | None
) -> EvalDataset:
    query = select(EvalDataset).where(EvalDataset.team_id == team_id, EvalDataset.name == name)
    if version is not None:
        query = query.where(EvalDataset.version == version)
    dataset = await session.scalar(query.order_by(EvalDataset.version.desc()).limit(1))
    if dataset is None:
        raise NotFoundError("Dataset not found")
    return dataset


async def _cases(session: AsyncSession, dataset: EvalDataset) -> list[EvalCase]:
    query = select(EvalCase).where(EvalCase.dataset_id == dataset.id).order_by(EvalCase.case_id)
    return list(await session.scalars(query))


class Planned:
    """A checked plan: everything it names exists, and every case fits every prompt version."""

    def __init__(
        self,
        plan: RunPlan,
        prompt: Prompt,
        contents: dict[int, PromptContent],
        dataset: EvalDataset,
        cases: list[EvalCase],
        catalog: Catalog,
        mode: ProviderMode,
    ) -> None:
        self.prompt, self.dataset, self.cases = prompt, dataset, cases
        found = {name: catalog.find(name) for name in plan.models}
        if unknown := [name for name, model in found.items() if model is None]:
            raise HTTPException(422, f"Unknown models: {', '.join(unknown)}")
        self.models = [model for model in found.values() if model]
        if len({model.id for model in self.models}) != len(plan.models):
            raise HTTPException(422, "models has a duplicate")
        today = datetime.now(UTC).date()
        cells = []
        for number, content in contents.items():
            sizes = [self._size(number, content, case) for case in cases]
            for model in self.models:
                rates = catalog.rates(model, today)
                output = min(plan.max_output_tokens, model.max_output_tokens)
                costs = [rates.ceiling_inr(size, output) for size in sizes]
                cells.append(
                    CellEstimate(
                        prompt_version=number,
                        model=model.id,
                        most_input_tokens=sum(sizes),
                        most_output_tokens=output * len(sizes),
                        maximum_inr=sum(costs, Decimal(0)),
                    )
                )
        self.estimate = Estimate(
            provider_mode=mode,
            calls=len(cells) * len(cases),
            maximum_inr=sum((cell.maximum_inr for cell in cells), Decimal(0)),
            pricing_version=catalog.pricing_version,
            cells=cells,
        )

    @staticmethod
    def _size(number: int, content: PromptContent, case: EvalCase) -> int:
        """The same upper bound the gateway reserves money for: one token per byte."""
        try:
            messages = content.render(case.variables)
        except PromptError as error:
            raise HTTPException(
                422, f"Case {case.case_id} does not fit version {number}: {error}"
            ) from None
        return len(json.dumps({"messages": messages}, ensure_ascii=False).encode())


async def _plan(
    session: AsyncSession, team_id: uuid.UUID, plan: RunPlan, catalog: Catalog, mode: ProviderMode
) -> Planned:
    prompt = await prompts.get_prompt(session, team_id, plan.prompt)
    contents = {}
    for number in plan.prompt_versions:
        content = prompts.content_of(await prompts.get_version(session, prompt, number))
        if content.messages[-1].role != "user":
            raise HTTPException(
                422, f"Version {number} must end with a user message, because a case adds none"
            )
        contents[number] = content
    dataset = await _get_dataset(session, team_id, plan.dataset, plan.dataset_version)
    cases = await _cases(session, dataset)
    return Planned(plan, prompt, contents, dataset, cases, catalog, mode)


async def _get_run(
    session: AsyncSession, team_id: uuid.UUID, run_id: uuid.UUID, *, lock: bool = False
) -> EvalRun:
    query = select(EvalRun).where(EvalRun.id == run_id, EvalRun.team_id == team_id)
    run = await session.scalar(query.with_for_update() if lock else query)
    if run is None:
        raise NotFoundError("Run not found")
    return run


def _run_view(run: EvalRun, prompt: str, dataset: str, version: int) -> RunView:
    names = {"prompt": prompt, "dataset": dataset, "dataset_version": version}
    given = {n: getattr(run, n) for n in RunView.model_fields if n not in names}
    return RunView.model_validate(given | names)


async def _view(session: AsyncSession, run: EvalRun) -> RunView:
    prompt = await session.get_one(Prompt, run.prompt_id)
    dataset = await session.get_one(EvalDataset, run.dataset_id)
    return _run_view(run, prompt.name, dataset.name, dataset.version)


async def _detail(session: AsyncSession, run: EvalRun) -> RunDetail:
    answered = EvalResult.status == CaseStatus.ANSWERED.value
    cell = EvalResult.prompt_version, EvalResult.model

    def number_of(status: CaseStatus) -> Any:
        return func.count().filter(EvalResult.status == status.value)

    def percentile(share: float) -> Any:
        return func.percentile_cont(share).within_group(EvalResult.latency_ms).filter(answered)

    rows = await session.execute(
        select(
            *cell,
            func.count().label("cases"),
            *[number_of(status).label(status.value) for status in CaseStatus],
            func.count().filter(EvalResult.correct).label("correct"),
            func.count().filter(answered, EvalResult.actual.is_(None)).label("unknown_label"),
            percentile(0.5).label("latency_ms_p50"),
            percentile(0.95).label("latency_ms_p95"),
            func.coalesce(func.sum(EvalResult.input_tokens), 0).label("input_tokens"),
            func.coalesce(func.sum(EvalResult.output_tokens), 0).label("output_tokens"),
        )
        .where(EvalResult.run_id == run.id)
        .group_by(*cell)
    )
    calls = (
        select(*cell, func.unnest(EvalResult.request_ids).label("request_id"))
        .where(EvalResult.run_id == run.id)
        .subquery()
    )
    costs = await session.execute(
        select(calls.c.prompt_version, calls.c.model, func.sum(UsageEntry.spend_inr))
        .join(UsageEntry, UsageEntry.request_id == calls.c.request_id)
        .where(UsageEntry.team_id == run.identity_team_id)
        .group_by(calls.c.prompt_version, calls.c.model)
    )
    spent = {(version, model): cost for version, model, cost in costs}
    # From the whole team, so a call whose reply was lost in a crash still counts.
    cost, reserved = (
        await session.execute(
            select(
                func.coalesce(func.sum(UsageEntry.spend_inr), 0),
                func.coalesce(func.sum(UsageEntry.hold_inr), 0),
            ).where(UsageEntry.team_id == run.identity_team_id)
        )
    ).one()
    finished = run.status == RunStatus.FINISHED.value
    cells = [
        Cell(
            **row,
            coverage=row["answered"] / row["cases"],
            accuracy=row["correct"] / row["cases"] if finished else None,
            cost_inr=spent.get((row["prompt_version"], row["model"]), Decimal(0)),
        )
        for row in rows.mappings()
    ]
    order = {
        (version, model): (place, column)
        for place, version in enumerate(run.prompt_versions)
        for column, model in enumerate(run.models)
    }
    cells.sort(key=lambda c: order[c.prompt_version, c.model])
    view = await _view(session, run)
    return RunDetail(
        **view.model_dump(),
        cases_done=sum(c.cases - c.pending for c in cells),
        cases_total=sum(c.cases for c in cells),
        cost_inr=cost,
        reserved_inr=reserved,
        cells=cells,
    )


def _same_request(run: RunView, body: RunCreate, models: list[str], budget: Decimal) -> bool:
    return (
        run.prompt == body.prompt
        and run.prompt_versions == body.prompt_versions
        and run.models == models
        and run.dataset == body.dataset
        and body.dataset_version in (None, run.dataset_version)
        and run.max_output_tokens == body.max_output_tokens
        and (body.budget_inr is None or run.budget_inr == budget)
    )


def _csv(run: RunDetail, results: list[ResultView]) -> str:
    out = io.StringIO()
    names = ["provider_mode", "run_id", *ResultView.model_fields]
    writer = csv.DictWriter(out, names, lineterminator="\r\n")
    writer.writeheader()
    for result in results:
        row = result.model_dump(mode="json") | {"request_ids": " ".join(result.request_ids)}
        # A reply can say anything, and spreadsheets run text that starts like a formula.
        if row["reply"] and row["reply"].lstrip()[:1] in ("=", "+", "-", "@"):
            row["reply"] = "'" + row["reply"]
        writer.writerow(row | {"provider_mode": run.provider_mode.value, "run_id": str(run.id)})
    return out.getvalue()


def create_evals_router(settings: ControlSettings, catalog: Catalog) -> APIRouter:
    router = APIRouter(prefix="/teams/{team_id}")
    mode = settings.provider_mode

    @router.post("/datasets", status_code=201)
    async def save_dataset(team_id: uuid.UUID, body: DatasetCreate, deps: Deps) -> DatasetView:
        async with deps.sessions.begin() as session:
            dataset = await add_dataset(session, team_id, body, actor=actor())
            await session.refresh(dataset)
            return DatasetView.model_validate(dataset)

    @router.get("/datasets")
    async def list_datasets(
        team_id: uuid.UUID,
        deps: Deps,
        limit: Limit = 50,
        offset: Annotated[int, Query(ge=0, le=10**6)] = 0,
    ) -> list[DatasetView]:
        """Every version, by name and then newest first."""
        async with deps.sessions() as session:
            await teams.get_team(session, team_id)
            rows = await session.scalars(
                select(EvalDataset)
                .where(EvalDataset.team_id == team_id)
                .order_by(EvalDataset.name, EvalDataset.version.desc())
                .limit(limit)
                .offset(offset)
            )
            return [DatasetView.model_validate(row) for row in rows]

    @router.get("/datasets/{name}")
    async def show_dataset(
        team_id: uuid.UUID,
        name: prompts.Name,
        deps: Deps,
        version: Annotated[int | None, Query(ge=1, le=2**31 - 1)] = None,
    ) -> DatasetDetail:
        async with deps.sessions() as session:
            await teams.get_team(session, team_id)
            dataset = await _get_dataset(session, team_id, name, version)
            cases = [
                CaseBody(id=c.case_id, variables=c.variables, expected=c.expected)
                for c in await _cases(session, dataset)
            ]
            view = DatasetView.model_validate(dataset)
            return DatasetDetail(**view.model_dump(), cases=cases)

    @router.post("/examples/refunds")
    async def add_refund_example(team_id: uuid.UUID, deps: Deps) -> ExamplesView:
        """Two versions of a refund classification prompt and an invented, labelled dataset. Does
        nothing for whatever the team already has under these names."""
        example = json.loads(EXAMPLES.read_text(encoding="utf-8"))
        name, wanted = example["prompt"]["name"], DatasetCreate.model_validate(example["dataset"])
        async with deps.sessions.begin() as session:
            await teams.get_team(session, team_id, lock=True)
            try:
                prompt = await prompts.get_prompt(session, team_id, name, lock=True)
            except NotFoundError:
                new = prompts.PromptCreate.model_validate(example["prompt"])
                prompt = await prompts.create_prompt(session, team_id, new, actor=actor())
                for version in example["versions"]:
                    body = prompts.VersionCreate.model_validate(version)
                    await prompts.add_version(session, prompt, body, actor=actor())
                await prompts.promote(session, prompt, 1, None, actor=actor())
            try:
                dataset = await _get_dataset(session, team_id, wanted.name, None)
            except NotFoundError:
                dataset = await add_dataset(session, team_id, wanted, actor=actor())
            return ExamplesView(
                prompt=name,
                versions=list(range(1, await prompts.last_number(session, prompt) + 1)),
                active_version=prompt.active_version,
                dataset=dataset.name,
                dataset_version=dataset.version,
                cases=len(await _cases(session, dataset)),
            )

    @router.post("/evals/estimate")
    async def estimate_run(team_id: uuid.UUID, body: RunPlan, deps: Deps) -> Estimate:
        """What a run could cost at most. Starts nothing."""
        async with deps.sessions() as session:
            return (await _plan(session, team_id, body, catalog, mode)).estimate

    @router.post("/evals", status_code=201)
    async def start_run(
        team_id: uuid.UUID, body: RunCreate, deps: Deps, response: Response
    ) -> RunView:
        if body.provider_mode is not mode:
            raise ConflictError(f"This platform uses {mode.value} providers. Say so to continue")
        if mode is ProviderMode.REAL and body.budget_inr is None:
            raise HTTPException(
                422, "Real calls cost money, so set budget_inr. /evals/estimate gives a bound"
            )
        async with deps.sessions.begin() as session:
            await teams.get_team(session, team_id, lock=True)
            planned = await _plan(session, team_id, body, catalog, mode)
            models = [model.id for model in planned.models]
            # Rounded up to what the column holds.
            budget = body.budget_inr
            if budget is None:
                budget = planned.estimate.maximum_inr.quantize(Decimal("0.01")) + Decimal("0.01")
            if body.idempotency_key:
                existing = await session.scalar(
                    select(EvalRun).where(
                        EvalRun.team_id == team_id,
                        EvalRun.idempotency_key == body.idempotency_key,
                    )
                )
                if existing:
                    view = await _view(session, existing)
                    if not _same_request(view, body, models, budget):
                        raise ConflictError("This idempotency_key belongs to a different run")
                    response.status_code = 200
                    return view
            run = EvalRun(
                team_id=team_id,
                prompt_id=planned.prompt.id,
                dataset_id=planned.dataset.id,
                prompt_versions=body.prompt_versions,
                models=models,
                max_output_tokens=body.max_output_tokens,
                provider_mode=mode.value,
                budget_inr=budget,
                estimate=planned.estimate.model_dump(mode="json"),
                idempotency_key=body.idempotency_key,
                status=RunStatus.QUEUED.value,
                cancel_requested=False,
                starts=0,
            )
            session.add(run)
            await session.flush()
            results = [
                {
                    "run_id": run.id,
                    "prompt_version": number,
                    "model": model,
                    "case_id": case.case_id,
                    "expected": case.expected,
                    "status": CaseStatus.PENDING.value,
                    "correct": False,
                    "tries": 0,
                    "request_ids": [],
                }
                for case in planned.cases
                for number in body.prompt_versions
                for model in models
            ]
            await session.execute(insert(EvalResult), results)
            teams.record(
                session,
                actor(),
                "eval.queued",
                team_id,
                run_id=str(run.id),
                provider_mode=mode.value,
                calls=len(results),
                budget_inr=str(budget),
            )
            await session.refresh(run)
            return await _view(session, run)

    @router.get("/evals")
    async def list_runs(
        team_id: uuid.UUID,
        deps: Deps,
        limit: Limit = 50,
        offset: Annotated[int, Query(ge=0, le=10**6)] = 0,
    ) -> list[RunView]:
        async with deps.sessions() as session:
            await teams.get_team(session, team_id)
            rows = await session.execute(
                select(EvalRun, Prompt.name, EvalDataset.name, EvalDataset.version)
                .join(Prompt, Prompt.id == EvalRun.prompt_id)
                .join(EvalDataset, EvalDataset.id == EvalRun.dataset_id)
                .where(EvalRun.team_id == team_id)
                .order_by(EvalRun.created_at.desc(), EvalRun.id)
                .limit(limit)
                .offset(offset)
            )
            return [_run_view(*row) for row in rows]

    @router.get("/evals/{run_id}")
    async def show_run(team_id: uuid.UUID, run_id: uuid.UUID, deps: Deps) -> RunDetail:
        async with deps.sessions() as session:
            return await _detail(session, await _get_run(session, team_id, run_id))

    @router.post("/evals/{run_id}/cancel")
    async def cancel_run(team_id: uuid.UUID, run_id: uuid.UUID, deps: Deps) -> RunView:
        """The worker stops within seconds. Finished cases are kept. Repeating this is harmless."""
        async with deps.sessions.begin() as session:
            run = await _get_run(session, team_id, run_id, lock=True)
            if run.status not in OPEN_RUNS and run.status != RunStatus.CANCELLED.value:
                raise ConflictError(f"This run has already {run.status}")
            if run.status in OPEN_RUNS and not run.cancel_requested:
                run.cancel_requested = True
                teams.record(session, actor(), "eval.cancel_requested", team_id, run_id=str(run.id))
                await session.flush()
            return await _view(session, run)

    async def _results(session: AsyncSession, run: EvalRun) -> list[ResultView]:
        rows = await session.scalars(
            select(EvalResult)
            .where(EvalResult.run_id == run.id)
            .order_by(EvalResult.case_id, EvalResult.prompt_version, EvalResult.model)
        )
        return [ResultView.model_validate(row) for row in rows]

    @router.get("/evals/{run_id}/results")
    async def show_results(team_id: uuid.UUID, run_id: uuid.UUID, deps: Deps) -> list[ResultView]:
        """Every case of every cell, at most 8,000 rows."""
        async with deps.sessions() as session:
            return await _results(session, await _get_run(session, team_id, run_id))

    @router.get("/evals/{run_id}/export")
    async def export_run(
        team_id: uuid.UUID,
        run_id: uuid.UUID,
        deps: Deps,
        format: Literal["csv", "json"] = "json",
    ) -> Response:
        async with deps.sessions() as session:
            row = await _get_run(session, team_id, run_id)
            run, results = await _detail(session, row), await _results(session, row)
        if format == "csv":
            text, kind = _csv(run, results), "text/csv; charset=utf-8"
        else:
            whole = {
                "run": run.model_dump(mode="json"),
                "results": [result.model_dump(mode="json") for result in results],
            }
            text, kind = json.dumps(whole, indent=1), "application/json"
        name = f"eval-{run.provider_mode.value}-{run.id}.{format}"
        headers = {
            "Content-Disposition": f'attachment; filename="{name}"',
            "Cache-Control": "no-store",
        }
        return Response(text, media_type=kind, headers=headers)

    return router
