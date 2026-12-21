"""Carries out eval runs by calling the gateway like any other client.

PostgreSQL is the queue. A worker holds a run by a lease that it keeps renewing. If it dies, the
lease runs out and another worker continues with the cases that have no result yet. A case stores
its result once, so doing one twice after a crash can cost a second call but never counts twice.

Every run has its own temporary team, limited to the run's budget and models. Its key exists only
in this process's memory: a worker that takes a run over issues a new one.
"""

import asyncio
import logging
import time
import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
from sqlalchemy import exists, func, or_, select, update
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from shared.config import EvalWorkerSettings
from shared.evals import MAX_REPLY_CHARS, OPEN_RUNS, CaseStatus, RunStatus, read_label
from shared.keys import generate_key
from shared.models import (
    ApiKey,
    AuditEntry,
    EvalCase,
    EvalDataset,
    EvalResult,
    EvalRun,
    Prompt,
    Team,
)
from shared.prompts import use_prompt
from shared.redaction import redact_text
from shared.teams import TeamConfig, TeamKind

log = logging.getLogger(__name__)
ACTOR = "eval-worker"
IDENTITY_LIFETIME = timedelta(days=1)  # a backstop: closing the run already ends it
STORE_ATTEMPTS = 3


class WrongModeError(Exception):
    """The gateway does not use the providers this run was started for."""


@dataclass(frozen=True)
class Job:
    run_id: uuid.UUID
    lease: str  # new each time a run is taken, so an earlier holder cannot write to it
    key: str = field(repr=False)
    prompt: str
    labels: list[str]
    max_output_tokens: int
    provider_mode: str


@dataclass(frozen=True)
class Case:
    prompt_version: int
    model: str
    case_id: str
    expected: str
    variables: dict[str, Any]


@dataclass
class Outcome:
    status: CaseStatus = CaseStatus.FAILED
    actual: str | None = None
    reply: str | None = None
    error_code: str | None = None
    latency_ms: int | None = None
    input_tokens: int | None = None
    output_tokens: int | None = None
    request_ids: list[str] = field(default_factory=list)
    tries: int = 0


class Runner:
    def __init__(
        self,
        sessions: async_sessionmaker[AsyncSession],
        client: httpx.AsyncClient,
        settings: EvalWorkerSettings,
    ) -> None:
        self._sessions = sessions
        self._client = client
        self._settings = settings
        self._lease = timedelta(seconds=settings.eval_lease_seconds)

    async def run_forever(self) -> None:
        while True:
            busy = False
            try:
                busy = await self.work_once()
            except Exception:  # the run stays in the queue, and `starts` limits how often
                log.warning("eval_run_interrupted", exc_info=True)
            if not busy:
                await asyncio.sleep(self._settings.eval_poll_seconds)

    async def work_once(self) -> bool:
        """Takes one run, if there is any, and works on it until it ends."""
        async with self._sessions.begin() as session:
            run = await session.scalar(
                select(EvalRun)
                .where(
                    EvalRun.status.in_(OPEN_RUNS),
                    or_(EvalRun.lease_until.is_(None), EvalRun.lease_until < func.now()),
                )
                .order_by(EvalRun.created_at, EvalRun.id)
                .limit(1)
                .with_for_update(skip_locked=True)
            )
            if run is None:
                return False
            job = await self._take(session, run)
        if job:
            log.info("eval_run_taken run=%s start=%s", job.run_id, run.starts)
            await self._carry_out(job)
        return True

    async def _take(self, session: AsyncSession, run: EvalRun) -> Job | None:
        if run.cancel_requested:
            await self._close(session, run, RunStatus.CANCELLED)
            return None
        if run.provider_mode != self._settings.provider_mode.value:
            # Agreeing to fixtures is not agreeing to pay, nor the other way round.
            await self._close(session, run, RunStatus.FAILED, "provider_mode_changed")
            return None
        if run.starts >= self._settings.eval_max_starts:
            await self._close(session, run, RunStatus.FAILED, "interrupted_too_often")
            return None
        lease = uuid.uuid4().hex
        run.status = RunStatus.RUNNING.value
        run.starts += 1
        run.started_at = run.started_at or datetime.now(UTC)
        run.lease_owner = lease
        run.lease_until = func.now() + self._lease
        key = await self._identity(session, run)
        prompt = await session.get_one(Prompt, run.prompt_id)
        dataset = await session.get_one(EvalDataset, run.dataset_id)
        await session.flush()
        return Job(
            run_id=run.id,
            lease=lease,
            key=key,
            prompt=prompt.name,
            labels=dataset.labels,
            max_output_tokens=run.max_output_tokens,
            provider_mode=run.provider_mode,
        )

    async def _identity(self, session: AsyncSession, run: EvalRun) -> str:
        now = datetime.now(UTC)
        if run.identity_team_id is None:
            owner = await session.get_one(Team, run.team_id)
            config = TeamConfig(
                rpm=1_000_000,  # eval_concurrency is the limit here
                monthly_token_cap=None,
                monthly_budget_inr=run.budget_inr,
                allowed_models=run.models,
                cache_enabled=False,
                blocked_topics=owner.blocked_topics,
            )
            team = Team(
                name=f"eval {run.id}",
                kind=TeamKind.EVAL_RUN.value,
                owner_team_id=owner.id,
                **config.model_dump(),
            )
            session.add(team)
            await session.flush()
            run.identity_team_id = team.id
            self._record(session, "team.created", team.id, kind=team.kind, run_id=str(run.id))
        team = await session.get_one(Team, run.identity_team_id)
        team.expires_at = now + IDENTITY_LIFETIME
        await self._revoke_keys(session, team.id)
        new = generate_key()
        key = ApiKey(team_id=team.id, prefix=new.prefix, key_hash=new.key_hash)
        session.add(key)
        await session.flush()
        self._record(session, "key.issued", team.id, key_id=str(key.id), prefix=key.prefix)
        return new.secret

    @staticmethod
    async def _revoke_keys(session: AsyncSession, team_id: uuid.UUID) -> None:
        await session.execute(
            update(ApiKey)
            .where(ApiKey.team_id == team_id, ApiKey.revoked_at.is_(None))
            .values(revoked_at=datetime.now(UTC))
        )

    @staticmethod
    def _record(session: AsyncSession, action: str, team_id: uuid.UUID, **detail: Any) -> None:
        session.add(AuditEntry(actor=ACTOR, action=action, team_id=team_id, detail=detail))

    async def _close(
        self, session: AsyncSession, run: EvalRun, status: RunStatus, problem: str | None = None
    ) -> None:
        await session.execute(
            update(EvalResult)
            .where(EvalResult.run_id == run.id, EvalResult.status == CaseStatus.PENDING.value)
            .values(status=CaseStatus.SKIPPED.value)
        )
        run.status, run.problem = status.value, problem
        run.finished_at = datetime.now(UTC)
        run.lease_owner = run.lease_until = None
        if run.identity_team_id:
            await self._revoke_keys(session, run.identity_team_id)
            team = await session.get_one(Team, run.identity_team_id)
            team.active = False
        self._record(session, f"eval.{status.value}", run.team_id, run_id=str(run.id))
        log.info("eval_run_closed run=%s status=%s problem=%s", run.id, status.value, problem)

    async def _finish(self, job: Job, status: RunStatus, problem: str | None = None) -> None:
        async with self._sessions.begin() as session:
            run = await session.scalar(
                select(EvalRun)
                .where(EvalRun.id == job.run_id, EvalRun.lease_owner == job.lease)
                .with_for_update()
            )
            if run:
                await self._close(session, run, status, problem)

    async def _release(self, job: Job, *, planned: bool) -> None:
        """Lets another worker continue at once, instead of when the lease runs out."""
        starts = EvalRun.starts - 1 if planned else EvalRun.starts
        async with asyncio.timeout(5), self._sessions.begin() as session:
            await session.execute(
                update(EvalRun)
                .where(EvalRun.id == job.run_id, EvalRun.lease_owner == job.lease)
                .values(lease_owner=None, lease_until=None, starts=starts)
            )

    async def _carry_out(self, job: Job) -> None:
        work = asyncio.create_task(self._work(job))
        keeper = asyncio.create_task(self._keep_lease(job))
        try:
            await asyncio.wait({work, keeper}, return_when=asyncio.FIRST_COMPLETED)
            if work.done():
                await self._finish(job, *self._verdict(work))
            elif await keeper:
                work.cancel()
                await asyncio.gather(work, return_exceptions=True)
                await self._finish(job, RunStatus.CANCELLED)
            else:
                log.warning("eval_lease_lost run=%s", job.run_id)
        except asyncio.CancelledError:
            await asyncio.gather(self._release(job, planned=True), return_exceptions=True)
            raise
        except Exception:
            await asyncio.gather(self._release(job, planned=False), return_exceptions=True)
            raise
        finally:
            for task in (work, keeper):
                task.cancel()
            await asyncio.gather(work, keeper, return_exceptions=True)

    @staticmethod
    def _verdict(work: asyncio.Task[None]) -> tuple[RunStatus, str | None]:
        try:
            work.result()
        except ExceptionGroup as errors:
            if errors.subgroup(WrongModeError):
                return RunStatus.FAILED, "provider_mode_changed"
            raise
        return RunStatus.FINISHED, None

    async def _keep_lease(self, job: Job) -> bool:
        """Returns True if the run was cancelled, and False if this worker no longer holds it."""
        interval = min(self._settings.eval_poll_seconds, self._lease.total_seconds() / 3)
        renew = (
            update(EvalRun)
            .where(EvalRun.id == job.run_id, EvalRun.lease_owner == job.lease)
            .values(lease_until=func.now() + self._lease)
            .returning(EvalRun.cancel_requested)
        )
        held_until = time.monotonic() + self._lease.total_seconds()
        while True:
            await asyncio.sleep(interval)
            asked = time.monotonic()
            try:
                async with asyncio.timeout(interval * 2), self._sessions.begin() as session:
                    cancelled = await session.scalar(renew)
            except (SQLAlchemyError, OSError):  # TimeoutError is an OSError
                log.warning("eval_lease_not_renewed run=%s", job.run_id, exc_info=True)
                if time.monotonic() > held_until:
                    return False
                continue
            if cancelled is None:
                return False
            if cancelled:
                return True
            held_until = asked + self._lease.total_seconds()

    async def _work(self, job: Job) -> None:
        query = (
            select(EvalResult, EvalCase.variables)
            .join(EvalRun, EvalRun.id == EvalResult.run_id)
            .join(
                EvalCase,
                (EvalCase.dataset_id == EvalRun.dataset_id)
                & (EvalCase.case_id == EvalResult.case_id),
            )
            .where(EvalResult.run_id == job.run_id, EvalResult.status == CaseStatus.PENDING.value)
            # By case, so every cell meets the same conditions at about the same time.
            .order_by(EvalResult.case_id, EvalResult.prompt_version, EvalResult.model)
        )
        async with self._sessions() as session:
            waiting = iter(
                [
                    Case(r.prompt_version, r.model, r.case_id, r.expected, variables)
                    for r, variables in await session.execute(query)
                ]
            )

        async def lane() -> None:
            for case in waiting:
                await self._store(job, case, await self._answer(job, case))

        async with asyncio.TaskGroup() as lanes:
            for _ in range(self._settings.eval_concurrency):
                lanes.create_task(lane())

    async def _store(self, job: Job, case: Case, outcome: Outcome) -> None:
        still_ours = exists().where(EvalRun.id == job.run_id, EvalRun.lease_owner == job.lease)
        statement = (
            update(EvalResult)
            .where(
                EvalResult.run_id == job.run_id,
                EvalResult.prompt_version == case.prompt_version,
                EvalResult.model == case.model,
                EvalResult.case_id == case.case_id,
                EvalResult.status == CaseStatus.PENDING.value,
                still_ours,
            )
            .values(
                status=outcome.status.value,
                actual=outcome.actual,
                correct=outcome.actual == case.expected,
                reply=outcome.reply,
                error_code=outcome.error_code,
                tries=outcome.tries,
                request_ids=outcome.request_ids,
                latency_ms=outcome.latency_ms,
                input_tokens=outcome.input_tokens,
                output_tokens=outcome.output_tokens,
                finished_at=datetime.now(UTC),
            )
        )
        for left in reversed(range(STORE_ATTEMPTS)):  # the call is already paid for
            try:
                async with self._sessions.begin() as session:
                    await session.execute(statement)
                return
            except (SQLAlchemyError, OSError):
                if not left:
                    raise
            await asyncio.sleep(1)

    async def _answer(self, job: Job, case: Case) -> Outcome:
        """One case, with retries for trouble that may pass. Never raises for a failed case."""
        settings = self._settings
        options = use_prompt(
            job.prompt, case.variables, version=case.prompt_version, strict_model=True
        )
        body = {
            "model": case.model,
            "messages": [],
            "max_completion_tokens": job.max_output_tokens,
            **options["extra_body"],
        }
        # The team's cache is off already. This says so for each request as well.
        headers = {"Authorization": f"Bearer {job.key}", "Cache-Control": "no-cache"}
        outcome = Outcome()
        while True:
            outcome.tries += 1
            pause = min(
                settings.eval_retry_base_seconds * 2 ** (outcome.tries - 1),
                settings.eval_retry_max_seconds,
            )
            started = time.perf_counter()
            try:
                reply = await self._client.post("/v1/chat/completions", json=body, headers=headers)
            except httpx.TimeoutException:
                outcome.error_code, again = "gateway_timeout", True
            except httpx.TransportError:
                outcome.error_code, again = "gateway_unreachable", True
            else:
                latency = round((time.perf_counter() - started) * 1000)
                if request_id := reply.headers.get("x-request-id"):
                    outcome.request_ids.append(request_id[:64])
                if reply.status_code == 200:
                    self._read(job, case, reply, outcome)
                    outcome.latency_ms = latency
                    return outcome
                outcome.error_code = _error_code(reply)
                again = (
                    reply.status_code in (408, 429) or reply.status_code >= 500
                ) and reply.headers.get("x-should-retry") != "false"
                asked = reply.headers.get("retry-after", "")
                if asked.isascii() and asked.isdigit():
                    pause = min(max(pause, float(asked)), settings.eval_retry_max_seconds)
            if not again or outcome.tries >= settings.eval_case_attempts:
                return outcome
            await asyncio.sleep(pause)

    def _read(self, job: Job, case: Case, reply: httpx.Response, outcome: Outcome) -> None:
        """Counts an answer only if it is from the model and prompt version being measured."""
        if reply.headers.get("x-tomato-provider-mode") != job.provider_mode:
            raise WrongModeError
        outcome.error_code = None
        try:
            body = reply.json()
            choice = body["choices"][0]
            text = choice["message"]["content"] or ""
            finish, model = choice["finish_reason"], body["model"]
            usage = body["usage"] or {}
            outcome.input_tokens = usage.get("prompt_tokens")
            outcome.output_tokens = usage.get("completion_tokens")
            outcome.reply = redact_text(text)[:MAX_REPLY_CHARS].replace("\0", "")
        except (ValueError, LookupError, TypeError, AttributeError):
            outcome.error_code = "invalid_response"
            return
        if model != case.model:
            outcome.error_code = "wrong_model"
        elif reply.headers.get("x-tomato-prompt") != f"{job.prompt}@{case.prompt_version}":
            outcome.error_code = "wrong_prompt_version"
        elif reply.headers.get("x-tomato-cache", "").startswith("hit"):
            outcome.error_code = "answer_was_cached"
        elif finish != "stop":
            outcome.error_code = "incomplete_reply"  # usually max_output_tokens
        else:
            outcome.status = CaseStatus.ANSWERED
            outcome.actual = read_label(text, job.labels)


def _error_code(reply: httpx.Response) -> str:
    try:
        code = reply.json()["error"]["code"]
    except (ValueError, LookupError, TypeError):
        code = None
    return code[:64] if isinstance(code, str) and code else f"http_{reply.status_code}"
