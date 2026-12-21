import pytest
from pydantic import ValidationError

from shared.config import GatewaySettings, ServiceSettings

VALID = {
    "TOMATO_DATABASE_URL": "postgresql+asyncpg://u:canary-secret@localhost/db",
    "TOMATO_REDIS_URL": "redis://:canary-secret@localhost:6379/0",
    "TOMATO_PORT": "8000",
}


def load(monkeypatch: pytest.MonkeyPatch, **overrides: str) -> GatewaySettings:
    for name, value in (VALID | overrides).items():
        monkeypatch.setenv(name, value)
    return GatewaySettings()


def test_defaults_are_local_and_offline(monkeypatch: pytest.MonkeyPatch) -> None:
    settings = load(monkeypatch)
    assert (settings.env.value, settings.provider_mode.value) == ("local", "fixture")
    assert settings.eval_enabled is False


@pytest.mark.parametrize("name", list(VALID))
def test_missing_required_setting_is_refused(monkeypatch: pytest.MonkeyPatch, name: str) -> None:
    for key, value in VALID.items():
        monkeypatch.setenv(key, value)
    monkeypatch.delenv(name)
    with pytest.raises(ValidationError):
        ServiceSettings()


REAL = {"TOMATO_PROVIDER_MODE": "real"}
KEYS = {"OPENAI_API_KEY": "canary-secret", "GEMINI_API_KEY": "canary-secret"}


@pytest.mark.parametrize(
    ("overrides", "message"),
    [
        ({"TOMATO_DATABASE_URL": "postgresql://u:canary-secret@h/d"}, r"postgresql\+asyncpg"),
        ({"TOMATO_REDIS_URL": "http://canary-secret@h"}, "redis://"),
        ({"TOMATO_ENV": "production"}, "fixture is not allowed"),
        ({"TOMATO_ENV": "evaluator"}, "fixture is not allowed"),
        (REAL, "OPENAI_API_KEY, GEMINI_API_KEY"),
        (REAL | {"OPENAI_API_KEY": "canary-secret"}, "requires GEMINI_API_KEY"),
        (
            REAL | KEYS | {"TOMATO_ENV": "production", "TOMATO_EVAL_ENABLED": "true"},
            "TOMATO_EVAL_ENABLED=true is not allowed",
        ),
    ],
)
def test_unsafe_configuration_is_refused_without_leaking_values(
    monkeypatch: pytest.MonkeyPatch, overrides: dict[str, str], message: str
) -> None:
    with pytest.raises(ValidationError, match=message) as error:
        load(monkeypatch, **overrides)
    assert "canary-secret" not in str(error.value)


def test_evaluator_with_both_keys_is_accepted(monkeypatch: pytest.MonkeyPatch) -> None:
    extra = {"TOMATO_ENV": "evaluator", "TOMATO_EVAL_ENABLED": "true"}
    assert load(monkeypatch, **(REAL | KEYS | extra)).eval_enabled is True


def test_secrets_are_masked_in_repr(monkeypatch: pytest.MonkeyPatch) -> None:
    assert "canary-secret" not in repr(load(monkeypatch, OPENAI_API_KEY="canary-secret"))


def test_provider_keys_are_never_sent_over_plain_http(monkeypatch: pytest.MonkeyPatch) -> None:
    with pytest.raises(ValidationError, match="must use https"):
        load(monkeypatch, TOMATO_OPENAI_BASE_URL="http://example.com/v1")
