"""Writes the API descriptions that the console's TypeScript types are made from.

tests/test_openapi.py fails when the committed files are out of date.
"""

import json
import os
from pathlib import Path
from typing import Any

from apps.control.app import create_app as create_control
from apps.refund_agent.app import create_app as create_refunds
from shared.config import ControlSettings, RefundSettings

FOLDER = Path(__file__).resolve().parents[2] / "web-tomato" / "lib" / "api"
# Nothing connects while an app is only being described.
PLACEHOLDERS = {
    "TOMATO_DATABASE_URL": "postgresql+asyncpg://nobody@localhost/none",
    "TOMATO_REDIS_URL": "redis://localhost:1/0",
    "TOMATO_PORT": "1",
    "TOMATO_ADMIN_TOKEN": "placeholder-" + "x" * 32,
    "TOMATO_REFUND_API_KEY": "tmt_" + "x" * 48,
    "TOMATO_REFUND_GATEWAY_URL": "http://localhost:1",
}


def describe() -> dict[str, dict[str, Any]]:
    os.environ.update(PLACEHOLDERS)
    return {
        "control": create_control(ControlSettings()).openapi(),
        "refunds": create_refunds(RefundSettings()).openapi(),
    }


def render(description: dict[str, Any]) -> str:
    return json.dumps(description, indent=1, sort_keys=True) + "\n"


def main() -> None:
    FOLDER.mkdir(parents=True, exist_ok=True)
    for name, description in describe().items():
        target = FOLDER / f"{name}.openapi.json"
        target.write_text(render(description), encoding="utf-8", newline="\n")
        print(f"Wrote {target}")


if __name__ == "__main__":
    main()
