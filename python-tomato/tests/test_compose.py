"""Static checks on the Compose file. They do not replace running it: CI does that."""

import re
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


def test_the_refund_agent_has_no_route_to_the_internet(compose: dict[str, Any]) -> None:
    networks = compose["services"]["refund-agent"]["networks"]
    assert "agents" in networks
    assert all(compose["networks"][name]["internal"] is True for name in networks)


@pytest.mark.parametrize(
    ("secret", "owners"),
    [
        ("groq_api_key", ["gateway"]),
        ("gemini_api_key", ["gateway"]),
        ("admin_token", ["control"]),
        ("refund_api_key", ["setup-refunds", "refund-agent"]),
        ("owner_database_url", ["migrate"]),
        ("app_db_password", ["migrate"]),
        ("postgres_password", ["postgres"]),
        ("redis_password", ["redis"]),
    ],
)
def test_each_secret_reaches_only_its_owner(
    compose: dict[str, Any], secret: str, owners: list[str]
) -> None:
    services = compose["services"].items()
    assert [n for n, s in services if secret in s.get("secrets", [])] == owners


def test_secrets_are_files_never_environment_values(compose: dict[str, Any]) -> None:
    for name, service in compose["services"].items():
        for variable, value in (service.get("environment") or {}).items():
            if variable.endswith("_FILE"):
                secret = value.removeprefix("/run/secrets/")
                assert secret in service["secrets"], f"{name} reads {secret} but does not mount it"
            else:
                assert not re.search(r"PASSWORD|TOKEN|API_KEY|_URL\b", variable) or variable in {
                    "TOMATO_REFUND_GATEWAY_URL",
                    "TOMATO_EVAL_GATEWAY_URL",
                }, f"{name} has {variable} in its environment"
                assert "${" not in str(value) or not re.search(r"PASSWORD|TOKEN|KEY", str(value))
    for secret in compose["secrets"].values():
        assert secret["file"].startswith("${TOMATO_SECRETS_DIR:-../.local/compose-secrets}/")


def test_services_use_their_own_role_and_only_migrate_owns_the_schema(
    compose: dict[str, Any],
) -> None:
    services = compose["services"]
    owners = [n for n, s in services.items() if "owner_database_url" in s.get("secrets", [])]
    assert owners == ["migrate"]
    assert services["migrate"]["command"] == ["python", "-m", "shared.migrate"]
    for name in ServiceName:
        assert "app_database_url" in services[name]["secrets"]


class _Loader(yaml.SafeLoader):
    """Reads Compose's !override and !reset tags as plain values."""


def _tagged(loader: yaml.SafeLoader, _: str, node: yaml.Node) -> Any:
    if isinstance(node, yaml.MappingNode):
        return loader.construct_mapping(node, deep=True)
    if isinstance(node, yaml.SequenceNode):
        return loader.construct_sequence(node, deep=True)
    return loader.construct_scalar(node)  # type: ignore[arg-type]


_Loader.add_multi_constructor("!", _tagged)


def test_a_deployment_publishes_only_https_and_its_redirect() -> None:
    text = (COMPOSE.parent / "compose.deploy.yaml").read_text("utf-8")
    override = yaml.load(text, _Loader)  # noqa: S506 - _Loader is a SafeLoader
    assert list(override["services"]) == ["proxy"]
    proxy = override["services"]["proxy"]
    assert proxy["ports"] == ["80:80", "443:443", "443:443/udp"]
    assert "./Caddyfile.deploy:/etc/caddy/Caddyfile:ro" in proxy["volumes"]
    assert "caddy-data:/data" in proxy["volumes"], "certificates survive a restart"


def test_an_api_only_deployment_leaves_the_web_app_to_vercel(compose: dict[str, Any]) -> None:
    text = (COMPOSE.parent / "compose.api-only.yaml").read_text("utf-8")
    override = yaml.load(text, _Loader)  # noqa: S506 - _Loader is a SafeLoader
    assert sorted(override["services"]) == ["proxy", "web"]
    assert override["services"]["web"] == {"profiles": ["bundled-web"]}, "web is not started"
    proxy = override["services"]["proxy"]
    assert "./Caddyfile.api:/etc/caddy/Caddyfile:ro" in proxy["volumes"]
    assert "caddy-data:/data" in proxy["volumes"], "certificates survive a restart"
    assert set(proxy["depends_on"]) == set(compose["services"]["proxy"]["depends_on"]) - {"web"}
    assert "TOMATO_WEB_ORIGIN" in proxy["environment"]
    assert "ports" not in proxy, "the published ports stay those of compose.deploy.yaml"


def _env_file(name: str) -> dict[str, str]:
    lines = (COMPOSE.parent / "deploy" / name).read_text("utf-8").splitlines()
    return dict(line.split("=", 1) for line in lines if line and not line.startswith("#"))


def test_only_the_evaluator_deployment_has_the_hooks() -> None:
    production = _env_file("production.env.example")
    evaluator = _env_file("evaluator.env.example")
    assert (production["TOMATO_ENV"], production["TOMATO_EVAL_ENABLED"]) == ("production", "false")
    assert (evaluator["TOMATO_ENV"], evaluator["TOMATO_EVAL_ENABLED"]) == ("evaluator", "true")
    assert production["COMPOSE_PROJECT_NAME"] != evaluator["COMPOSE_PROJECT_NAME"]
    assert production["TOMATO_SECRETS_DIR"] != evaluator["TOMATO_SECRETS_DIR"]
    for settings in production, evaluator:
        assert settings["TOMATO_PROVIDER_MODE"] == "real"
        assert settings["TOMATO_WEB_ORIGIN"] == "", "both serve the web app themselves by default"
        assert not any(re.search(r"PASSWORD|TOKEN|API_KEY", name) for name in settings)
    assert int(production["TOMATO_EVAL_MONTHLY_BUDGET_INR"]) == 0
    assert 0 < int(evaluator["TOMATO_EVAL_MONTHLY_BUDGET_INR"])
