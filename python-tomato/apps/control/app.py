"""Control API. Will own /api/admin/* and /api/eval/* from Phase 01."""

import logging
from datetime import UTC, datetime

from fastapi import FastAPI, Request, Response

from shared.capabilities import NOT_IMPLEMENTED
from shared.config import ServiceSettings
from shared.contracts import CheckState, OverallState, ServiceName, ServiceStatus, SystemStatus
from shared.dependencies import Dependencies
from shared.heartbeat import read_service_statuses
from shared.service import create_service, get_dependencies

log = logging.getLogger(__name__)


async def _services(deps: Dependencies) -> list[ServiceStatus]:
    try:
        return await read_service_statuses(deps.redis)
    except Exception:
        log.warning("heartbeat_read_failed", exc_info=True)
        detail = "Unknown while Redis is unreachable"
        return [
            ServiceStatus(name=name, state=CheckState.UNKNOWN, detail=detail)
            for name in ServiceName
        ]


def create_app(settings: ServiceSettings) -> FastAPI:
    app = create_service(ServiceName.CONTROL, settings)

    @app.get("/api/health")
    async def system_status(request: Request, response: Response) -> SystemStatus:
        """Public, deliberately coarse: component states only, no hosts, versions or errors."""
        deps = get_dependencies(request)
        dependencies = await deps.check()
        services = await _services(deps)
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
