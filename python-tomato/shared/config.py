"""Environment configuration. Invalid settings stop a process before it starts serving."""

from enum import StrEnum
from typing import Self
from urllib.parse import urlsplit

from pydantic import Field, SecretStr, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Environment(StrEnum):
    LOCAL = "local"
    TEST = "test"
    EVALUATOR = "evaluator"
    PRODUCTION = "production"


class ProviderMode(StrEnum):
    FIXTURE = "fixture"
    REAL = "real"


DEPLOYED = {Environment.EVALUATOR, Environment.PRODUCTION}


class DatabaseSettings(BaseSettings):
    # hide_input_in_errors: a validation error must never echo a connection string.
    model_config = SettingsConfigDict(
        env_prefix="TOMATO_", extra="ignore", hide_input_in_errors=True
    )

    database_url: SecretStr

    @model_validator(mode="after")
    def _check_database_url(self) -> Self:
        if urlsplit(self.database_url.get_secret_value()).scheme != "postgresql+asyncpg":
            raise ValueError("TOMATO_DATABASE_URL must use the postgresql+asyncpg:// scheme")
        return self


class ServiceSettings(DatabaseSettings):
    """Settings every long-running process needs. Holds no provider credentials."""

    env: Environment = Environment.LOCAL
    provider_mode: ProviderMode = ProviderMode.FIXTURE
    eval_enabled: bool = False
    redis_url: SecretStr
    log_level: str = Field(default="INFO", pattern="^(DEBUG|INFO|WARNING|ERROR)$")
    bind_host: str = "127.0.0.1"
    port: int = Field(ge=1, le=65535)
    shutdown_grace_seconds: int = Field(default=20, ge=1, le=300)
    heartbeat_interval_seconds: float = Field(default=5, gt=0, le=60)
    dependency_timeout_seconds: float = Field(default=2, gt=0, le=10)

    @model_validator(mode="after")
    def _check_environment(self) -> Self:
        if urlsplit(self.redis_url.get_secret_value()).scheme not in {"redis", "rediss"}:
            raise ValueError("TOMATO_REDIS_URL must use the redis:// or rediss:// scheme")
        if self.env in DEPLOYED and self.provider_mode is ProviderMode.FIXTURE:
            raise ValueError(
                "TOMATO_PROVIDER_MODE=fixture is not allowed in a deployed environment"
            )
        if self.env is Environment.PRODUCTION and self.eval_enabled:
            raise ValueError("TOMATO_EVAL_ENABLED=true is not allowed when TOMATO_ENV=production")
        return self


class ControlSettings(ServiceSettings):
    """Only the control API receives the admin token."""

    admin_token: SecretStr = Field(min_length=32)
    eval_team_ttl_hours: int = Field(default=24, ge=1, le=24 * 30)
    eval_max_teams_per_hour: int = Field(default=1000, ge=1)


class GatewaySettings(ServiceSettings):
    """Only the gateway receives provider keys."""

    config_cache_ttl_seconds: float = Field(default=10, ge=0, le=60)
    config_cache_max_entries: int = Field(default=10_000, ge=1)

    openai_api_key: SecretStr | None = Field(default=None, validation_alias="OPENAI_API_KEY")
    gemini_api_key: SecretStr | None = Field(default=None, validation_alias="GEMINI_API_KEY")

    @model_validator(mode="after")
    def _check_provider_keys(self) -> Self:
        if self.provider_mode is ProviderMode.REAL:
            keys = {"OPENAI_API_KEY": self.openai_api_key, "GEMINI_API_KEY": self.gemini_api_key}
            missing = [n for n, v in keys.items() if v is None or not v.get_secret_value().strip()]
            if missing:
                raise ValueError(f"TOMATO_PROVIDER_MODE=real requires {', '.join(missing)}")
        return self
