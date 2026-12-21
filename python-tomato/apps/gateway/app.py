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

from apps.gateway.completions import create_chat_completion
from apps.gateway.directory import TeamContext, TeamDirectory
from apps.gateway.errors import install_error_handlers, invalid_api_key, temporarily_unavailable
from apps.gateway.health import ProviderHealth
from apps.gateway.providers.registry import build_providers
from shared.catalog import load_catalog
from shared.config import GatewaySettings, ProviderMode
from shared.contracts import ServiceName
from shared.dependencies import Dependencies
from shared.service import create_service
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
    if settings.provider_mode is ProviderMode.REAL:
        log.warning("real_provider_mode budgets and rate limits are not enforced until Phase 05")

    @contextlib.asynccontextmanager
    async def directory(app: FastAPI, deps: Dependencies) -> AsyncIterator[None]:
        app.state.directory = TeamDirectory(
            deps.engine,
            ttl_seconds=settings.config_cache_ttl_seconds,
            max_entries=settings.config_cache_max_entries,
            timeout_seconds=settings.dependency_timeout_seconds,
        )
        app.state.health = ProviderHealth(deps.redis, settings)
        listener = asyncio.create_task(app.state.directory.listen())
        try:
            yield
        finally:
            listener.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await listener
            for provider in providers.values():
                await provider.close()

    app = create_service(ServiceName.GATEWAY, settings, resources=directory)
    install_error_handlers(app)

    @app.post("/v1/chat/completions", response_model=None)
    async def chat_completions(request: Request, team: AuthenticatedTeam) -> Response:
        return await create_chat_completion(
            request,
            team,
            settings=settings,
            catalog=catalog,
            providers=providers,
            health=request.app.state.health,
        )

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
