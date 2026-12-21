"""Gateway process. Will own /v1/* from Phase 01; today it only serves health probes."""

from shared.config import GatewaySettings
from shared.contracts import ServiceName
from shared.service import create_service, run_service


def main() -> None:
    settings = GatewaySettings()
    run_service(ServiceName.GATEWAY, create_service(ServiceName.GATEWAY, settings), settings)


if __name__ == "__main__":
    main()
