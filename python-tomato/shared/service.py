"""Common process shell: lifespan, health probes and graceful shutdown.

Contains no service-specific behaviour, so services share it without importing each other.
"""

import asyncio
import contextlib
import logging
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import AbstractAsyncContextManager

import uvicorn
from fastapi import FastAPI, Request, Response

from shared.config import ServiceSettings
from shared.contracts import CheckState, Liveness, Readiness, ServiceName
from shared.dependencies import Dependencies
from shared.heartbeat import heartbeat_key, publish_heartbeats
from shared.logs import configure_logging

log = logging.getLogger(__name__)
SERVICE_HEADER = "X-Tomato-Service"


def get_dependencies(request: Request) -> Dependencies:
    deps: Dependencies = request.app.state.deps
    return deps


Resources = Callable[[FastAPI, Dependencies], AbstractAsyncContextManager[None]]


def create_service(
    name: ServiceName, settings: ServiceSettings, resources: Resources | None = None
) -> FastAPI:
    """`resources` holds anything service-specific that must live as long as the process."""

    @contextlib.asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        deps = Dependencies(settings)
        app.state.deps = deps
        beats = asyncio.create_task(
            publish_heartbeats(name, deps, settings.heartbeat_interval_seconds)
        )
        log.info("service_started")
        try:
            async with resources(app, deps) if resources else contextlib.nullcontext():
                yield
        finally:
            beats.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await beats
            # Best effort: the key expires by itself if Redis is already gone.
            with contextlib.suppress(Exception):
                await deps.redis.delete(heartbeat_key(name))
            await deps.close()
            log.info("service_stopped")

    app = FastAPI(title=f"Tomato {name.value}", lifespan=lifespan, docs_url=None, redoc_url=None)

    @app.middleware("http")
    async def identify_service(
        request: Request, call_next: Callable[[Request], Awaitable[Response]]
    ) -> Response:
        response = await call_next(request)
        response.headers[SERVICE_HEADER] = name.value
        return response

    @app.get("/healthz")
    async def healthz() -> Liveness:
        """The process is running. Never touches a dependency."""
        return Liveness(service=name)

    @app.get("/readyz")
    async def readyz(request: Request, response: Response) -> Readiness:
        """The process can do useful work right now."""
        checks = await get_dependencies(request).check()
        ready = all(c.state is CheckState.OK for c in checks)
        if not ready:
            response.status_code = 503
        return Readiness(service=name, ready=ready, checks=checks)

    return app


def run_service(name: ServiceName, app: FastAPI, settings: ServiceSettings) -> None:
    configure_logging(name.value, settings.log_level)
    uvicorn.run(
        app,
        host=settings.bind_host,
        port=settings.port,
        log_config=None,
        access_log=False,  # request lines may carry sensitive query strings
        server_header=False,
        timeout_graceful_shutdown=settings.shutdown_grace_seconds,
    )
