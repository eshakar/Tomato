"""Eval worker: health probes, and the runner in the background."""

import asyncio
import contextlib
from collections.abc import AsyncIterator

import httpx
from fastapi import FastAPI

from apps.eval_worker.runner import Runner
from shared.config import EvalWorkerSettings
from shared.contracts import ServiceName
from shared.dependencies import Dependencies
from shared.service import create_service, system_certificates


def create_app(settings: EvalWorkerSettings) -> FastAPI:
    @contextlib.asynccontextmanager
    async def running(_: FastAPI, deps: Dependencies) -> AsyncIterator[None]:
        timeout = httpx.Timeout(settings.eval_request_timeout_seconds, connect=5)
        async with httpx.AsyncClient(
            base_url=settings.eval_gateway_url,
            timeout=timeout,
            trust_env=False,
            verify=system_certificates(),
        ) as client:
            runner = Runner(deps.sessions, client, settings)
            background = asyncio.create_task(runner.run_forever())
            try:
                yield
            finally:
                # Gives the run back, so the next worker continues it right away.
                background.cancel()
                await asyncio.gather(background, return_exceptions=True)

    return create_service(ServiceName.EVAL_WORKER, settings, resources=running)
