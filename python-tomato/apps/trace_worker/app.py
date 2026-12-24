"""Trace worker: health probes, and in the background the trace consumer and the spend alerts
(apps/trace_worker/alerts.py)."""

import asyncio
import contextlib
import logging
from collections.abc import AsyncIterator

from fastapi import FastAPI
from redis.exceptions import RedisError

from apps.trace_worker.alerts import Alerts
from apps.trace_worker.consumer import Consumer
from shared.config import TraceWorkerSettings
from shared.contracts import ServiceName
from shared.dependencies import Dependencies
from shared.service import create_service

log = logging.getLogger(__name__)


def create_app(settings: TraceWorkerSettings) -> FastAPI:
    @contextlib.asynccontextmanager
    async def consuming(_: FastAPI, deps: Dependencies) -> AsyncIterator[None]:
        consumer = Consumer(deps.redis, deps.engine, settings)
        interval = settings.heartbeat_interval_seconds
        background = [
            asyncio.create_task(consumer.run_forever()),
            asyncio.create_task(consumer.tidy_forever()),
            asyncio.create_task(consumer.reporter.run_forever(deps.redis, interval)),
            asyncio.create_task(Alerts(deps.engine, deps.redis, settings).run_forever()),
        ]
        try:
            yield
        finally:
            # Whatever is cut off here was not acknowledged, so a worker picks it up again.
            for task in background:
                task.cancel()
            await asyncio.gather(*background, return_exceptions=True)
            try:
                await consumer.reporter.leave(deps.redis, interval)
            except (RedisError, OSError):
                log.warning("trace_report_failed", exc_info=True)

    return create_service(ServiceName.TRACE_WORKER, settings, resources=consuming)
