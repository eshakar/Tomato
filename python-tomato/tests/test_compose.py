"""Static checks on the Compose file. They do not replace running it: CI does that."""

from pathlib import Path
from typing import Any

import pytest
import yaml

from shared.contracts import ServiceName

COMPOSE = Path(__file__).resolve().parents[2] / "infra" / "compose.yaml"


@pytest.fixture(scope="module")
def compose() -> dict[str, Any]:
    loaded: dict[str, Any] = yaml.safe_load(COMPOSE.read_text(encoding="utf-8"))
    return loaded


def test_only_the_proxy_is_published_and_only_on_loopback(compose: dict[str, Any]) -> None:
    published = {name: s["ports"] for name, s in compose["services"].items() if "ports" in s}
    assert list(published) == ["proxy"]
    assert all(port.startswith("127.0.0.1:") for port in published["proxy"])


def test_data_stores_sit_on_an_internal_network(compose: dict[str, Any]) -> None:
    services = compose["services"]
    assert compose["networks"]["data"]["internal"] is True
    assert services["postgres"]["networks"] == services["redis"]["networks"] == ["data"]
    assert "data" not in services["proxy"]["networks"] + services["web"]["networks"]


def test_every_service_waits_for_the_migration(compose: dict[str, Any]) -> None:
    for name in ServiceName:
        condition = compose["services"][name]["depends_on"]["migrate"]["condition"]
        assert condition == "service_completed_successfully"


def test_provider_keys_reach_only_the_gateway(compose: dict[str, Any]) -> None:
    holders = {
        name
        for name, service in compose["services"].items()
        if {"OPENAI_API_KEY", "GEMINI_API_KEY"} & set(service.get("environment", {}))
    }
    assert holders == {"gateway"}
