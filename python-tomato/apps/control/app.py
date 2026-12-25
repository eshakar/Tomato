"""Control API: /api/admin/*, /api/eval/* and the public health summary."""

import asyncio
import logging
from datetime import UTC, datetime

import httpx
from fastapi import FastAPI, Request, Response
from starlette.responses import JSONResponse

from apps.control.admin import create_admin_router
from apps.control.alerts import create_admin_alerts_router
from apps.control.client import create_client_router
from apps.control.evals import create_evals_router
from apps.control.evaluator import create_evaluator_router
from apps.control.experiments import create_experiments_router
from apps.control.prompts import create_prompts_router
from apps.control.refund_demo import create_refund_demo_router
from apps.control.reports import create_reports_router
from apps.control.sessions import create_admin_check, create_session_router
from apps.control.shadow import create_shadow_router
from apps.control.teams import ConflictError, NotFoundError
from shared.billing import Ledger
from shared.capabilities import NOT_IMPLEMENTED
from shared.catalog import load_catalog
from shared.config import ControlSettings
from shared.contracts import CheckState, OverallState, ServiceName, ServiceStatus, SystemStatus
from shared.dependencies import Dependencies
from shared.heartbeat import read_service_statuses
from shared.service import create_service, get_dependencies, system_certificates

log = logging.getLogger(__name__)
PROBE_SECONDS = 8  # a paused service may have to start first


async def _ask(name: ServiceName, url: str) -> ServiceStatus:
    try:
        async with httpx.AsyncClient(
            timeout=PROBE_SECONDS, trust_env=False, verify=system_certificates()
        ) as client:
            ready = (await client.get(f"{url.rstrip('/')}/readyz")).status_code == 200
    except httpx.HTTPError:
        log.warning("service_probe_failed name=%s", name.value, exc_info=True)
        return ServiceStatus(name=name, state=CheckState.FAILED, detail="Not reachable")
    if not ready:
        return ServiceStatus(name=name, state=CheckState.FAILED, detail="Running, not ready")
    return ServiceStatus(name=name, state=CheckState.OK, detail="Process ready")


async def _services(deps: Dependencies, urls: dict[ServiceName, str]) -> list[ServiceStatus]:
    asked = {s.name: s for s in await asyncio.gather(*(_ask(n, u) for n, u in urls.items()))}
    return [asked.get(status.name, status) for status in await _heartbeats(deps)]


async def _heartbeats(deps: Dependencies) -> list[ServiceStatus]:
    try:
        return await read_service_statuses(deps.redis)
    except Exception:
        log.warning("heartbeat_read_failed", exc_info=True)
        detail = "Unknown while Redis is unreachable"
        return [
            ServiceStatus(name=name, state=CheckState.UNKNOWN, detail=detail)
            for name in ServiceName
        ]


def create_app(settings: ControlSettings) -> FastAPI:
    app = create_service(ServiceName.CONTROL, settings)
    catalog = load_catalog(settings.catalog_path)
    probed = {
        ServiceName.GATEWAY: settings.gateway_url,
        ServiceName.REFUND_AGENT: settings.refund_agent_url,
    }
    urls = {name: url for name, url in probed.items() if url}
    app.include_router(
        create_admin_router(
            create_admin_check(settings),
            catalog,
            lambda deps: Ledger(
                deps.engine,
                mode=settings.provider_mode,
                zone=settings.billing_timezone,
                evaluator_budget_inr=settings.eval_monthly_budget_inr,
                pending_seconds=0,  # the gateway reconciles; this service only reads
            ),
            create_reports_router(settings, catalog),
            create_prompts_router(),
            create_experiments_router(settings),
            create_shadow_router(settings, catalog),
            create_evals_router(settings, catalog),
            create_refund_demo_router(settings),
            create_admin_alerts_router(settings),
        )
    )
    app.include_router(create_session_router(settings))
    app.include_router(create_client_router(settings, catalog))
    if settings.eval_enabled:
        app.include_router(create_evaluator_router(settings))

    @app.exception_handler(NotFoundError)
    async def not_found(_: Request, error: NotFoundError) -> JSONResponse:
        return JSONResponse({"detail": str(error)}, 404)

    @app.exception_handler(ConflictError)
    async def conflict(_: Request, error: ConflictError) -> JSONResponse:
        return JSONResponse({"detail": str(error)}, 409)

    @app.get("/api/health")
    async def system_status(request: Request, response: Response) -> SystemStatus:
        """Public, deliberately coarse: component states only, no hosts, versions or errors."""
        deps = get_dependencies(request)
        dependencies = await deps.check()
        services = await _services(deps, urls)
        states = [d.state for d in dependencies] + [s.state for s in services]
        ok = all(state is CheckState.OK for state in states)
        response.status_code = 200 if ok else 503
        response.headers["Cache-Control"] = "no-store"
        return SystemStatus(
            status=OverallState.OK if ok else OverallState.DEGRADED,
            environment=settings.env.value,
            provider_mode=settings.provider_mode.value,
            checked_at=datetime.now(UTC),
            dependencies=dependencies,
            services=services,
            not_implemented=list(NOT_IMPLEMENTED),
        )

    return app
