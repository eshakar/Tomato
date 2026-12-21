"""Refund agent process: a reference app that reaches models only through the gateway."""

from apps.refund_agent.app import create_app
from shared.config import RefundSettings
from shared.contracts import ServiceName
from shared.service import run_service


def main() -> None:
    settings = RefundSettings()
    run_service(ServiceName.REFUND_AGENT, create_app(settings), settings)


if __name__ == "__main__":
    main()
