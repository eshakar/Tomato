"""Eval worker process: runs queued prompt and model comparisons through the gateway."""

from apps.eval_worker.app import create_app
from shared.config import EvalWorkerSettings
from shared.contracts import ServiceName
from shared.service import run_service


def main() -> None:
    settings = EvalWorkerSettings()
    run_service(ServiceName.EVAL_WORKER, create_app(settings), settings)


if __name__ == "__main__":
    main()
