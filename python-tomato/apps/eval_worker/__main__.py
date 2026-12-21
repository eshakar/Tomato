"""Eval worker process. Runs no jobs until Phase 08; today only health probes."""

from shared.config import ServiceSettings
from shared.contracts import ServiceName
from shared.service import create_service, run_service


def main() -> None:
    settings = ServiceSettings()
    run_service(
        ServiceName.EVAL_WORKER, create_service(ServiceName.EVAL_WORKER, settings), settings
    )


if __name__ == "__main__":
    main()
