"""Gateway application. /v1/* on the public origin."""

import asyncio
import contextlib
import uuid
from collections.abc import AsyncIterator
from datetime import datetime
from typing import Annotated

from fastapi import Depends, FastAPI, Request, Response
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel
from sqlalchemy.exc import SQLAlchemyError

from apps.gateway.directory import TeamContext, TeamDirectory
from apps.gateway.errors import install_error_handlers, invalid_api_key, temporarily_unavailable
from shared.config import GatewaySettings
from shared.contracts import ServiceName
from shared.dependencies import Dependencies
from shared.service import create_service
from shared.teams import TeamConfig

_bearer = HTTPBearer(auto_error=False)


async def authenticate(
    request: Request,
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(_bearer)],
) -> TeamContext:
    """The only way into /v1. Chat completions will use this same dependency."""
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
    @contextlib.asynccontextmanager
    async def directory(app: FastAPI, deps: Dependencies) -> AsyncIterator[None]:
        app.state.directory = TeamDirectory(
            deps.engine,
            ttl_seconds=settings.config_cache_ttl_seconds,
            max_entries=settings.config_cache_max_entries,
            timeout_seconds=settings.dependency_timeout_seconds,
        )
        listener = asyncio.create_task(app.state.directory.listen())
        try:
            yield
        finally:
            listener.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await listener

    app = create_service(ServiceName.GATEWAY, settings, resources=directory)
    install_error_handlers(app)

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
