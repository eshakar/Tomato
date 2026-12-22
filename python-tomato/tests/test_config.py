from pathlib import Path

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


def test_secrets_can_come_from_files(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    # Docker secrets are files, so they never appear in the environment or `docker inspect`.
    files = {
        "TOMATO_DATABASE_URL": "postgresql+asyncpg://u:canary-secret@db/tomato\n",
        "OPENAI_API_KEY": "file-openai-key\n",
        "GEMINI_API_KEY": "file-gemini-key",
    }
    for name, content in files.items():
        (tmp_path / name).write_text(content, encoding="utf-8")
        monkeypatch.setenv(f"{name}_FILE", str(tmp_path / name))
    monkeypatch.setenv("TOMATO_REDIS_URL", VALID["TOMATO_REDIS_URL"])
    monkeypatch.setenv("TOMATO_PORT", "8000")
    for name, value in REAL.items():
        monkeypatch.setenv(name, value)
    settings = GatewaySettings()
    assert settings.database_url.get_secret_value() == files["TOMATO_DATABASE_URL"].strip()
    assert settings.openai_api_key is not None and settings.gemini_api_key is not None
    keys = settings.openai_api_key.get_secret_value(), settings.gemini_api_key.get_secret_value()
    assert keys == ("file-openai-key", "file-gemini-key")


def test_a_secret_file_problem_is_refused_without_its_contents(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    secret = tmp_path / "url"
    secret.write_text("postgresql+asyncpg://u:canary-secret@db/tomato", encoding="utf-8")
    monkeypatch.setenv("TOMATO_DATABASE_URL_FILE", str(secret))
    with pytest.raises(ValueError, match="not both") as error:
        load(monkeypatch)
    assert "canary-secret" not in str(error.value)
    monkeypatch.delenv("TOMATO_DATABASE_URL")
    monkeypatch.setenv("TOMATO_DATABASE_URL_FILE", str(tmp_path / "missing"))
    with pytest.raises(ValueError, match="cannot be read"):
        GatewaySettings()


def test_an_empty_secret_file_means_unset(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    # Fixture mode has no provider keys, but Compose still mounts their (empty) files.
    (tmp_path / "key").write_text("\n", encoding="utf-8")
    monkeypatch.setenv("OPENAI_API_KEY_FILE", str(tmp_path / "key"))
    assert load(monkeypatch).openai_api_key is None
