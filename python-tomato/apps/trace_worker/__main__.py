"""Trace worker process: stores request traces from the Redis Stream in PostgreSQL."""

from apps.trace_worker.app import create_app
from shared.config import TraceWorkerSettings
from shared.contracts import ServiceName
from shared.service import run_service


def main() -> None:
    settings = TraceWorkerSettings()
    run_service(ServiceName.TRACE_WORKER, create_app(settings), settings)


if __name__ == "__main__":
    main()
