"""Shadow traffic: a sampled copy of an answered request, sent to a candidate model afterwards.

The production answer is complete before anything here happens, and `offer` never waits: it reads
memory, samples, and puts the copy in a bounded queue, or drops it if the queue is full. A few
workers send each copy once, without streaming and without tools, so the candidate can never ask
for anything to be done. Copies still waiting when the gateway stops are dropped. The calls are
metered against the team's shadow team, whose monthly budget is the shadow limit, and never touch
the production breaker or speed statistics.

The copy is the redacted request (SafeChatRequest). It stays in memory, and only numbers about the
pair are stored: times, how close the two answers are in meaning, and checks. Costs are read from
the ledger by request ID.
"""

import asyncio
import logging
import random
import uuid
from collections import Counter
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import insert
from sqlalchemy.ext.asyncio import AsyncEngine

from apps.gateway.directory import ShadowPlan, TeamContext, TeamDirectory
from apps.gateway.dispatch import Dispatcher
from apps.gateway.encoder import EncoderPool
from apps.gateway.errors import GatewayError
from apps.gateway.guardrails import SafeChatRequest
from apps.gateway.health import Permit, ProviderHealth
from apps.gateway.metering import Billing
from apps.gateway.providers.types import Completion, Provider, ProviderError
from apps.gateway.routing import plan_route
from apps.gateway.structured import OutputContract
from shared.catalog import Catalog, ModelSpec
from shared.config import GatewaySettings
from shared.models import ShadowResult
from shared.providers import ProviderName
from shared.shadow import ShadowStatus, cosine
from shared.teams import RouteStrategy, TeamKind

log = logging.getLogger(__name__)


class ReadOnlyHealth(ProviderHealth):
    """The breaker as the shadow worker sees it: it may look, never change anything.

    A model whose breaker is open, or being probed, is not called. Shadow failures and successes
    are not recorded, so shadow traffic can never open, close or probe a production breaker.
    """

    def __init__(self, inner: ProviderHealth) -> None:  # no super().__init__: it delegates
        self._inner = inner

    async def acquire(self, model: ModelSpec) -> Permit:
        permit = await self._inner.acquire(model)
        if permit.probe:  # the probe belongs to production traffic: hand it straight back
            await self._inner.released(model, permit)
            return Permit(allowed=False, retry_after=permit.retry_after)
        return permit

    async def failed(self, model: ModelSpec, permit: Permit) -> None:
        pass

    async def succeeded(self, model: ModelSpec, permit: Permit) -> None:
        pass

    async def released(self, model: ModelSpec, permit: Permit) -> None:
        pass

    def note_first_token(self, model: ModelSpec, milliseconds: float) -> None:
        pass


@dataclass(frozen=True)
class Production:
    """What the shadow is compared with. `ms` is the whole answer, from the call to its end."""

    request_id: str
    model: ModelSpec
    completion: Completion
    ms: int
    streamed: bool


@dataclass(frozen=True)
class Job:
    team_id: uuid.UUID
    plan: ShadowPlan
    chat: SafeChatRequest
    production: Production


def ineligible(chat: SafeChatRequest, plan: ShadowPlan, production: Production) -> str | None:
    """Why this answered request must not be copied. Checked before sampling."""
    if chat.uses_tools:
        return "tools"  # a tool call could be acted on; the copy would also need the results
    if production.model.id == plan.model:
        return "same_model"
    if not (production.completion.content or production.completion.refusal):
        return "no_text"
    return None


def _text(completion: Completion) -> str:
    return completion.content or completion.refusal or ""


class Shadow:
    def __init__(
        self,
        settings: GatewaySettings,
        *,
        catalog: Catalog,
        directory: TeamDirectory,
        providers: dict[ProviderName, Provider],
        health: ProviderHealth,
        billing: Billing,
        encoder: EncoderPool,
        engine: AsyncEngine,
        counters: Any,  # Reporter: counts go to GET /api/admin/traces/health
        sample: Any = random.random,
    ) -> None:
        self._settings = settings
        self._catalog = catalog
        self._directory = directory
        self._providers = providers
        self._health = ReadOnlyHealth(health)
        self._billing = billing
        self._encoder = encoder
        self._engine = engine
        self._counters = counters
        self._sample = sample
        self._queue: asyncio.Queue[Job] = asyncio.Queue(max(1, settings.shadow_queue_size))
        self.counts: Counter[str] = Counter()

    def _count(self, name: str) -> None:
        self.counts[name] += 1
        self._counters.add(**{f"shadow_{name}": 1})

    def offer(
        self,
        team: TeamContext,
        chat: SafeChatRequest,
        production: Production,
        *,
        cached: bool,
        chaos: bool,
    ) -> None:
        """Synchronous and quick: it must never hold up the answer it follows."""
        if self._settings.shadow_queue_size == 0 or team.team_kind is not TeamKind.STANDARD:
            return
        plan = self._directory.shadow_now(team.team_id)
        if plan is None:
            return
        reason = "cache_hit" if cached else "chaos" if chaos else ineligible(chat, plan, production)
        if reason:
            self._count(f"skipped_{reason}")
            return
        if self._sample() >= plan.sample_rate:
            return
        try:
            self._queue.put_nowait(Job(team.team_id, plan, chat, production))
        except asyncio.QueueFull:
            self._count("dropped_queue_full")
            return
        self._count("queued")

    async def run_forever(self) -> None:
        workers = [asyncio.create_task(self._work()) for _ in range(self._settings.shadow_workers)]
        try:
            await asyncio.gather(*workers)
        finally:
            for worker in workers:
                worker.cancel()
            await asyncio.gather(*workers, return_exceptions=True)

    async def _work(self) -> None:
        while True:
            job = await self._queue.get()
            try:
                await self.process(job)
            except asyncio.CancelledError:
                raise
            except Exception:
                self._count("errors")
                log.exception("shadow_failed")
            finally:
                self._queue.task_done()

    async def process(self, job: Job) -> None:
        settings = self._settings
        request_id = f"req_{uuid.uuid4().hex}"
        # No tools, no stream, the candidate only, and the production answer's output limit.
        chat = job.chat.changed(
            model=job.plan.model,
            stream=False,
            stream_options=None,
            tools=None,
            tool_choice=None,
            parallel_tool_calls=None,
        )
        deadline = asyncio.get_running_loop().time() + settings.request_deadline_seconds
        status, error_code, completion, shadow_ms = ShadowStatus.ANSWERED, None, None, None
        try:
            route = plan_route(
                self._catalog,
                chat,
                strategy=RouteStrategy.CHEAPEST,
                allowed=[job.plan.model],
                measured_ttft_ms={},
                today=datetime.now(UTC).date(),
                strict=True,
            )
        except GatewayError as error:
            status, error_code = ShadowStatus.UNSUPPORTED, error.code
        else:
            meter = self._billing.meter(job.plan.team, request_id)
            dispatcher = Dispatcher(self._providers, self._health, settings, meter)
            try:
                answer = await dispatcher.run(route, chat, deadline)
                completion = answer.completion
                # The answering call alone, as for production: no ledger hold, no waits between.
                shadow_ms = route.attempts[-1].duration_ms if route.attempts else None
            except (GatewayError, ProviderError, TimeoutError) as error:
                code = error.code if isinstance(error, GatewayError) else "provider_error"
                error_code = code
                if code in ("budget_exceeded", "token_cap_exceeded"):
                    status = ShadowStatus.OVER_BUDGET
                elif route.skipped_open and not route.attempts:
                    status = ShadowStatus.PAUSED
                else:
                    status = ShadowStatus.FAILED
        await self._store(job, request_id, status, error_code, completion, shadow_ms)
        self._count(status.value)

    async def _similarity(self, a: str, b: str) -> float | None:
        limit = self._settings.shadow_score_chars
        if not a or not b or self._encoder.not_ready:
            return None
        try:
            first, second = await asyncio.gather(
                self._encoder.encode(a[:limit]), self._encoder.encode(b[:limit])
            )
        except RuntimeError:
            return None
        return round(cosine(first, second), 4)

    async def _store(
        self,
        job: Job,
        request_id: str,
        status: ShadowStatus,
        error_code: str | None,
        completion: Completion | None,
        shadow_ms: int | None,
    ) -> None:
        production = job.production
        wanted = job.chat.response_format and job.chat.response_format.json_schema
        contract = OutputContract(wanted.schema_) if wanted else None
        mine = _text(production.completion)
        theirs = _text(completion) if completion else None
        row = {
            "team_id": job.team_id,
            "shadow_team_id": job.plan.team.team_id,
            "request_id": production.request_id,
            "shadow_request_id": request_id,
            "provider_mode": self._settings.provider_mode.value,
            "production_model": production.model.id,
            "shadow_model": job.plan.model,
            "status": status.value,
            "error_code": error_code,
            "streamed": production.streamed,
            "production_ms": production.ms,
            "shadow_ms": shadow_ms,
            "similarity": await self._similarity(mine, theirs) if theirs else None,
            "schema_asked": contract is not None,
            "production_valid": not contract.problems(mine) if contract else None,
            "shadow_valid": not contract.problems(theirs) if contract and theirs else None,
            "production_refusal": production.completion.refusal is not None,
            "shadow_refusal": completion.refusal is not None if completion else None,
            "shadow_finish_reason": completion.finish_reason[:32] if completion else None,
            "production_chars": len(mine),
            "shadow_chars": len(theirs) if theirs is not None else None,
        }
        async with asyncio.timeout(self._settings.dependency_timeout_seconds):
            async with self._engine.begin() as connection:
                await connection.execute(insert(ShadowResult).values(row))
