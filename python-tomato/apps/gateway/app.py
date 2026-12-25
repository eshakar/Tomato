"""Gateway application. /v1/* on the public origin."""

import asyncio
import contextlib
import logging
import uuid
from collections.abc import AsyncIterator
from datetime import datetime
from typing import Annotated

from fastapi import Depends, FastAPI, Request, Response
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel
from sqlalchemy.exc import SQLAlchemyError

from apps.gateway.cache import SemanticCache
from apps.gateway.completions import create_chat_completion
from apps.gateway.directory import TeamContext, TeamDirectory
from apps.gateway.encoder import EncoderPool
from apps.gateway.errors import (
    GatewayError,
    install_error_handlers,
    invalid_api_key,
    temporarily_unavailable,
)
from apps.gateway.feedback import FeedbackRecorded, FeedbackRequest, FeedbackStore
from apps.gateway.health import ProviderHealth
from apps.gateway.metering import Billing
from apps.gateway.providers.registry import build_providers
from apps.gateway.ratelimit import RateLimiter
from apps.gateway.shadow import Shadow
from apps.gateway.traces import Trace, TracePublisher, TraceRequests
from shared.billing import Ledger
from shared.catalog import load_catalog
from shared.config import GatewaySettings
from shared.contracts import ServiceName
from shared.dependencies import Dependencies
from shared.service import FinishBeforeReply, create_service
from shared.teams import TeamConfig

log = logging.getLogger(__name__)

_bearer = HTTPBearer(auto_error=False)


async def authenticate(
    request: Request,
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(_bearer)],
) -> TeamContext:
    """The only way into /v1. Every route there uses this dependency."""
    if credentials is None:
        raise invalid_api_key()
    directory: TeamDirectory = request.app.state.directory
    try:
        team = await directory.resolve(credentials.credentials)
    except (SQLAlchemyError, OSError):  # TimeoutError is an OSError
        raise temporarily_unavailable() from None
    if team is None:
        raise invalid_api_key()
    return team


AuthenticatedTeam = Annotated[TeamContext, Depends(authenticate)]


class ProbeResponse(BaseModel):
    team_id: uuid.UUID
    team_name: str
    key_prefix: str
    key_valid_until: datetime | None
    config_version: int
    config: TeamConfig


def create_app(settings: GatewaySettings) -> FastAPI:
    catalog = load_catalog(settings.catalog_path)
    providers = build_providers(settings)
    traces = TracePublisher(settings)

    @contextlib.asynccontextmanager
    async def directory(app: FastAPI, deps: Dependencies) -> AsyncIterator[None]:
        app.state.directory = TeamDirectory(
            deps.engine,
            ttl_seconds=settings.config_cache_ttl_seconds,
            max_entries=settings.config_cache_max_entries,
            timeout_seconds=settings.dependency_timeout_seconds,
        )
        app.state.health = ProviderHealth(deps.redis, settings)
        app.state.limiter = RateLimiter(deps.redis, settings)
        app.state.feedback = FeedbackStore(deps.engine, settings.dependency_timeout_seconds)
        ledger = Ledger(
            deps.engine,
            mode=settings.provider_mode,
            zone=settings.billing_timezone,
            evaluator_budget_inr=settings.eval_monthly_budget_inr,
            pending_seconds=settings.billing_pending_seconds,
        )
        app.state.billing = billing = Billing(ledger, catalog, settings, deps.redis)
        encoder = EncoderPool(settings.encoder_folder, settings.cache_encoder_threads)
        app.state.cache = cache = SemanticCache(deps.engine, encoder, settings)
        app.state.shadow = shadow = Shadow(
            settings,
            catalog=catalog,
            directory=app.state.directory,
            providers=providers,
            health=app.state.health,
            billing=billing,
            encoder=encoder,
            engine=deps.engine,
            counters=traces.reporter,
        )
        background = [
            asyncio.create_task(encoder.warm_up()),
            asyncio.create_task(cache.run_forever()),
            asyncio.create_task(app.state.directory.listen()),
            asyncio.create_task(billing.reconcile_forever()),
            asyncio.create_task(traces.run_forever(deps.redis, app.state.limiter)),
            asyncio.create_task(shadow.run_forever()),
        ]
        try:
            yield
        finally:
            for task in background:
                task.cancel()
            await asyncio.gather(*background, return_exceptions=True)
            await billing.drain()
            await cache.drain()
            await traces.drain(deps.redis)
            encoder.close()
            for provider in providers.values():
                await provider.close()

    app = create_service(ServiceName.GATEWAY, settings, resources=directory)
    install_error_handlers(app)
    app.add_middleware(TraceRequests, publisher=traces, provider_mode=settings.provider_mode.value)
    app.state.traces = traces

    async def finish() -> None:
        state = app.state
        work = (state.billing.drain(), state.cache.drain(), traces.sent())
        for problem in await asyncio.gather(*work, return_exceptions=True):
            if isinstance(problem, Exception):
                log.warning("work_not_finished_before_reply", exc_info=problem)

    if settings.finish_before_reply:  # added last, so it is outside the trace of the request
        app.add_middleware(FinishBeforeReply, finish=finish)

    @app.post("/v1/chat/completions", response_model=None)
    async def chat_completions(request: Request, team: AuthenticatedTeam) -> Response:
        trace: Trace = request.state.trace
        trace.team = team
        # First, so that every request with a valid key counts once, even one refused later.
        turn = await request.app.state.limiter.take(team.key_id, team.config.rpm)
        trace.shared_rate_limit = turn.shared
        if not turn.allowed:
            raise turn.refusal()
        try:
            response = await create_chat_completion(
                request,
                team,
                settings=settings,
                catalog=catalog,
                directory=request.app.state.directory,
                providers=providers,
                health=request.app.state.health,
                billing=request.app.state.billing,
                cache=request.app.state.cache,
                trace=trace,
                shadow=request.app.state.shadow,
            )
        except GatewayError as error:
            error.headers = turn.headers() | (error.headers or {})
            raise
        response.headers.update(turn.headers())
        return response

    @app.post("/v1/tomato/feedback")
    async def feedback(
        body: FeedbackRequest, request: Request, response: Response, team: AuthenticatedTeam
    ) -> FeedbackRecorded:
        """Success or failure, and an optional score, for one request an experiment assigned."""
        # Its own allowance at the key's rate, so reporting never uses up chat requests.
        turn = await request.app.state.limiter.take(
            uuid.uuid5(team.key_id, "feedback"), team.config.rpm
        )
        if not turn.allowed:
            raise turn.refusal()
        store: FeedbackStore = request.app.state.feedback
        recorded = await store.record(team.team_id, body)
        response.headers.update(turn.headers())
        response.headers["Cache-Control"] = "no-store"
        return recorded

    @app.get("/v1/tomato/probe")
    async def probe(team: AuthenticatedTeam, response: Response) -> ProbeResponse:
        """Shows a key's own team and the settings the gateway is applying to it."""
        response.headers["Cache-Control"] = "no-store"
        return ProbeResponse(
            team_id=team.team_id,
            team_name=team.team_name,
            key_prefix=team.key_prefix,
            key_valid_until=team.valid_until,
            config_version=team.config_version,
            config=team.config,
        )

    return app
