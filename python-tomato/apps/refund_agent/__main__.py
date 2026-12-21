"""Refund agent process. Will own /api/refunds/* from Phase 09; today only health probes."""

from shared.config import ServiceSettings
from shared.contracts import ServiceName
from shared.service import create_service, run_service


def main() -> None:
    settings = ServiceSettings()
    run_service(
        ServiceName.REFUND_AGENT, create_service(ServiceName.REFUND_AGENT, settings), settings
    )


if __name__ == "__main__":
    main()
