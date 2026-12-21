"""Gateway process."""

from apps.gateway.app import create_app
from shared.config import GatewaySettings
from shared.contracts import ServiceName
from shared.service import run_service


def main() -> None:
    settings = GatewaySettings()
    run_service(ServiceName.GATEWAY, create_app(settings), settings)


if __name__ == "__main__":
    main()
