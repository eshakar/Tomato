"""Control API process."""

from apps.control.app import create_app
from shared.config import ServiceSettings
from shared.contracts import ServiceName
from shared.service import run_service


def main() -> None:
    settings = ServiceSettings()
    run_service(ServiceName.CONTROL, create_app(settings), settings)


if __name__ == "__main__":
    main()
