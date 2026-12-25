"""Common process shell: lifespan, health probes and graceful shutdown.

Contains no service-specific behaviour, so services share it without importing each other.
"""

import asyncio
import contextlib
import logging
import ssl
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import AbstractAsyncContextManager

import uvicorn
from fastapi import FastAPI, Request, Response
from starlette.datastructures import MutableHeaders
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from shared.config import ServiceSettings
from shared.contracts import CheckState, Liveness, Readiness, ServiceName
from shared.dependencies import Dependencies
from shared.heartbeat import heartbeat_key, publish_heartbeats
from shared.logs import configure_logging

log = logging.getLogger(__name__)
SERVICE_HEADER = "X-Tomato-Service"


def system_certificates() -> ssl.SSLContext:
    """For calls to another service. A host may sign those with its own certificate and add it to
    the system's list, as Vercel does. httpx would only trust the list it ships with."""
    return ssl.create_default_context()


class IdentifyResponses:
    """Adds the service name and a new request id to every response.

    Plain ASGI: Starlette's function middleware wraps the response body, which would hide
    client disconnects from streaming endpoints.
    """

    def __init__(self, app: ASGIApp, service: str) -> None:
        self._app = app
        self._service = service

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self._app(scope, receive, send)
            return
        request_id = f"req_{uuid.uuid4().hex}"
        scope.setdefault("state", {})["request_id"] = request_id

        async def send_identified(message: Message) -> None:
            if message["type"] == "http.response.start":
                headers = MutableHeaders(scope=message)
                headers[SERVICE_HEADER] = self._service
                headers["X-Request-Id"] = request_id
            await send(message)

        await self._app(scope, receive, send_identified)


class FinishBeforeReply:
    """Holds back the end of each response until `finish` returns.

    For a host that pauses the process between requests, such as a Vercel Function: work left
    for after the reply could wait there for hours. A stream still arrives as it is made; only
    its end waits. Plain ASGI, for the same reason as IdentifyResponses.
    """

    def __init__(self, app: ASGIApp, finish: Callable[[], Awaitable[None]]) -> None:
        self._app = app
        self._finish = finish

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self._app(scope, receive, send)
            return
        end: list[Message] = []

        async def hold_end(message: Message) -> None:
            if message["type"] == "http.response.body" and not message.get("more_body", False):
                end.append(message)
            else:
                await send(message)

        try:
            await self._app(scope, receive, hold_end)
        finally:  # also when the client has left: the money is still counted
            await self._finish()
        for message in end:
            await send(message)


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

    app.add_middleware(IdentifyResponses, service=name.value)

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
