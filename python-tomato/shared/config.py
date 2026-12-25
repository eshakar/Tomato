"""Environment configuration. Invalid settings stop a process before it starts serving."""

import os
from decimal import Decimal
from enum import StrEnum
from pathlib import Path
from typing import Annotated, Any, Self
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

from pydantic import AfterValidator, Field, SecretStr, model_validator
from pydantic.fields import FieldInfo
from pydantic_settings import (
    BaseSettings,
    PydanticBaseSettingsSource,
    SettingsConfigDict,
)

from shared.keys import looks_like_key


def _is_team_key(value: SecretStr) -> SecretStr:
    if not looks_like_key(value.get_secret_value()):
        raise ValueError("must be a Tomato team key, which starts with tmt_")
    return value


# Long enough that nobody can guess it, because it may have been made outside the platform.
RefundKey = Annotated[SecretStr, Field(min_length=40), AfterValidator(_is_team_key)]


class Environment(StrEnum):
    LOCAL = "local"
    TEST = "test"
    EVALUATOR = "evaluator"
    PRODUCTION = "production"


class ProviderMode(StrEnum):
    FIXTURE = "fixture"
    REAL = "real"


DEPLOYED = {Environment.EVALUATOR, Environment.PRODUCTION}


def setting_names(settings: type[BaseSettings], name: str, field: FieldInfo) -> tuple[str, str]:
    """The key pydantic validates under, and the environment variable it is read from."""
    if isinstance(field.validation_alias, str):
        return field.validation_alias, field.validation_alias.upper()
    prefix = settings.model_config.get("env_prefix", "")
    return name, f"{prefix}{name}".upper()


def read_secret_file(variable: str) -> str | None:
    """The value of `variable`, from the file `variable_FILE` names. An empty file means unset."""
    path = os.environ.get(f"{variable}_FILE")
    if not path:
        return None
    if os.environ.get(variable):
        raise ValueError(f"set {variable} or {variable}_FILE, not both")
    try:
        return Path(path).read_text(encoding="utf-8").strip() or None
    except OSError:
        raise ValueError(f"{variable}_FILE names a file that cannot be read") from None


class SecretFiles(PydanticBaseSettingsSource):
    """Reads any setting NAME from the file that NAME_FILE names. Docker secrets are files, so a
    secret given this way never appears in a container's environment."""

    def get_field_value(self, field: FieldInfo, field_name: str) -> tuple[Any, str, bool]:
        return None, field_name, False  # unused: __call__ reads every field at once

    def __call__(self) -> dict[str, Any]:
        values: dict[str, Any] = {}
        for name, field in self.settings_cls.model_fields.items():
            key, variable = setting_names(self.settings_cls, name, field)
            if (value := read_secret_file(variable)) is not None:
                values[key] = value
        return values


class DatabaseSettings(BaseSettings):
    # hide_input_in_errors: a validation error must never echo a connection string.
    model_config = SettingsConfigDict(
        env_prefix="TOMATO_", extra="ignore", hide_input_in_errors=True
    )

    database_url: SecretStr

    @classmethod
    def settings_customise_sources(
        cls,
        settings_cls: type[BaseSettings],
        init_settings: PydanticBaseSettingsSource,
        env_settings: PydanticBaseSettingsSource,
        dotenv_settings: PydanticBaseSettingsSource,
        file_secret_settings: PydanticBaseSettingsSource,
    ) -> tuple[PydanticBaseSettingsSource, ...]:
        return init_settings, env_settings, SecretFiles(settings_cls), dotenv_settings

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
    # Opened when first needed, then kept. Others wait for one to come free.
    database_connections: int = Field(default=15, ge=1, le=200)
    # The Redis Stream that carries traces. Also the prefix of the keys used to monitor it.
    trace_stream: str = Field(default="tomato:traces", min_length=1, max_length=100)
    catalog_path: Path | None = None
    # Monthly limits start again at midnight on the 1st in this time zone.
    billing_timezone: str = "Asia/Kolkata"
    # Shared by all evaluator teams together each month, whatever each one was given.
    eval_monthly_budget_inr: Decimal = Field(default=Decimal(1000), ge=0)
    # Spend alert webhooks may go to http and private addresses: a local receiver. Unset, only
    # when TOMATO_ENV=local. Never in a deployed environment (shared/webhooks.py).
    webhook_allow_private: bool | None = None

    @property
    def private_webhooks_allowed(self) -> bool:
        if self.webhook_allow_private is None:
            return self.env is Environment.LOCAL
        return self.webhook_allow_private

    @model_validator(mode="after")
    def _check_environment(self) -> Self:
        if urlsplit(self.redis_url.get_secret_value()).scheme not in {"redis", "rediss"}:
            raise ValueError("TOMATO_REDIS_URL must use the redis:// or rediss:// scheme")
        if self.env in DEPLOYED and self.provider_mode is ProviderMode.FIXTURE:
            raise ValueError(
                "TOMATO_PROVIDER_MODE=fixture is not allowed in a deployed environment"
            )
        if self.env in DEPLOYED and self.webhook_allow_private:
            raise ValueError(
                "TOMATO_WEBHOOK_ALLOW_PRIVATE=true is not allowed in a deployed environment"
            )
        if self.env is Environment.PRODUCTION and self.eval_enabled:
            raise ValueError("TOMATO_EVAL_ENABLED=true is not allowed when TOMATO_ENV=production")
        try:
            ZoneInfo(self.billing_timezone)
        except (OSError, ValueError, LookupError):
            raise ValueError("TOMATO_BILLING_TIMEZONE is not a known time zone") from None
        return self


class ControlSettings(ServiceSettings):
    """Only the control API receives the admin token."""

    admin_token: SecretStr = Field(min_length=32)
    # Optional. Reads aggregate metrics and nothing else, for the MCP server (apps/metrics_mcp).
    metrics_reader_token: SecretStr | None = Field(default=None, min_length=32)
    # Only where these services are paused between requests (docs/deployment.md, Vercel). They
    # cannot send heartbeats then, so the public health page asks them directly.
    gateway_url: str | None = Field(default=None, pattern=r"^https?://")
    refund_agent_url: str | None = Field(default=None, pattern=r"^https?://")
    eval_team_ttl_hours: int = Field(default=24, ge=1, le=24 * 30)
    eval_max_teams_per_hour: int = Field(default=1000, ge=1)

    @model_validator(mode="after")
    def _check_reader_token(self) -> Self:
        reader = self.metrics_reader_token
        if reader and reader.get_secret_value() == self.admin_token.get_secret_value():
            raise ValueError("the metrics reader token must differ from the admin token")
        return self


class TraceWorkerSettings(ServiceSettings):
    trace_batch_size: int = Field(default=100, ge=1, le=500)
    # A trace that another worker took this long ago, and never finished, is taken over.
    trace_claim_idle_seconds: float = Field(default=60, gt=0)
    # A trace that was handed out this often without being stored is set aside.
    trace_max_deliveries: int = Field(default=5, ge=1)
    trace_retention_days: int = Field(default=30, ge=1)
    # How often spending is compared with each team's alert thresholds.
    alert_check_seconds: float = Field(default=15, ge=1, le=300)


class EvalWorkerSettings(ServiceSettings):
    # Inside the private network. Runs go through the gateway like any other client.
    eval_gateway_url: str = Field(pattern=r"^https?://")
    eval_concurrency: int = Field(default=4, ge=1, le=64)
    eval_case_attempts: int = Field(default=3, ge=1, le=10)
    eval_retry_base_seconds: float = Field(default=1, gt=0, le=60)
    eval_retry_max_seconds: float = Field(default=20, gt=0, le=300)
    # A little longer than the gateway's own deadline.
    eval_request_timeout_seconds: float = Field(default=310, gt=0, le=3700)
    eval_poll_seconds: float = Field(default=2, gt=0, le=60)
    # Another worker takes over a run this long after its worker was last heard from.
    eval_lease_seconds: float = Field(default=60, gt=0)
    eval_max_starts: int = Field(default=5, ge=1)


class RefundSettings(ServiceSettings):
    """The refund agent has one way to reach a model: the gateway, with its own team key."""

    refund_api_key: RefundKey
    refund_gateway_url: str = Field(pattern=r"^https?://")
    refund_model: str = Field(default="auto", min_length=1, max_length=200)
    refund_max_model_calls: int = Field(default=6, ge=1, le=20)  # in one turn
    refund_max_output_tokens: int = Field(default=2048, ge=16)
    refund_turn_seconds: float = Field(default=120, gt=0, le=900)
    refund_max_turns: int = Field(default=20, ge=1, le=40)
    refund_max_conversations: int = Field(default=20, ge=1)  # of one customer

    @model_validator(mode="after")
    def _cannot_reach_a_provider(self) -> Self:
        keys = ("GROQ_API_KEY", "GEMINI_API_KEY", "OPENAI_API_KEY")
        if found := [n for n in keys if os.environ.get(n)]:
            raise ValueError(f"the refund agent must not be given {', '.join(found)}")
        host = urlsplit(self.refund_gateway_url).hostname or ""
        if f".{host}".endswith((".groq.com", ".googleapis.com", ".openai.com")):
            raise ValueError("TOMATO_REFUND_GATEWAY_URL must be the Tomato gateway")
        return self


class GatewaySettings(ServiceSettings):
    """Only the gateway receives provider keys."""

    # Finish the ledger, cache and trace work before a reply ends, because the host pauses this
    # process between requests (shared/service.py).
    finish_before_reply: bool = False
    config_cache_ttl_seconds: float = Field(default=10, ge=0, le=60)
    config_cache_max_entries: int = Field(default=10_000, ge=1)

    max_request_bytes: int = Field(default=4 * 1024 * 1024, ge=1024)
    # One limit for the whole request, and one for silence: before the first byte or between two.
    request_deadline_seconds: float = Field(default=300, gt=0, le=3600)
    provider_idle_timeout_seconds: float = Field(default=60, gt=0, le=600)
    # A non-streamed reply stays silent until it is complete, so it gets longer.
    provider_response_timeout_seconds: float = Field(default=150, gt=0, le=3600)

    # Used when a request sets no limit. It is sent to the provider, so a reply cannot cost more
    # than was reserved for it.
    default_max_output_tokens: int = Field(default=8192, ge=1)
    # How long a call with unknown usage waits before its whole reservation is charged.
    billing_pending_seconds: float = Field(default=900, ge=0)
    billing_reconcile_seconds: float = Field(default=60, gt=0)

    # Finding a cached answer may take this long. After that the request goes to a model.
    cache_timeout_seconds: float = Field(default=0.25, gt=0, le=5)
    cache_encoder_threads: int = Field(default=2, ge=1, le=64)
    cache_max_entries_per_team: int = Field(default=10_000, ge=0)
    cache_purge_seconds: float = Field(default=300, gt=0)
    encoder_folder: Path = Path(__file__).resolve().parent.parent / "encoder"

    # Finished traces wait here for Redis. When it is full, new ones are dropped and counted.
    trace_buffer_size: int = Field(default=5000, ge=1)
    # Gateways stop adding to the stream at about this length, until the worker catches up.
    trace_stream_max_length: int = Field(default=20_000, ge=1)

    provider_max_attempts: int = Field(default=4, ge=1, le=10)
    retry_base_seconds: float = Field(default=0.25, gt=0, le=10)
    retry_after_max_seconds: float = Field(default=5, ge=0, le=60)
    breaker_failure_threshold: int = Field(default=5, ge=1, le=1000)
    # Shadow traffic (apps/gateway/shadow.py). 0 turns it off in this process. Each waiting item
    # holds one request and its answer in memory, so the queue is small.
    shadow_queue_size: int = Field(default=50, ge=0, le=10_000)
    shadow_workers: int = Field(default=2, ge=1, le=32)
    shadow_score_chars: int = Field(default=2000, ge=100, le=20_000)
    breaker_window_seconds: float = Field(default=30, gt=0, le=3600)
    breaker_open_seconds: float = Field(default=30, gt=0, le=3600)
    health_timeout_seconds: float = Field(default=0.25, gt=0, le=5)
    groq_base_url: str = "https://api.groq.com/openai/v1/"
    gemini_base_url: str = "https://generativelanguage.googleapis.com/v1beta/openai/"

    groq_api_key: SecretStr | None = Field(default=None, validation_alias="GROQ_API_KEY")
    gemini_api_key: SecretStr | None = Field(default=None, validation_alias="GEMINI_API_KEY")

    @model_validator(mode="after")
    def _check_base_urls(self) -> Self:
        for url in (urlsplit(self.groq_base_url), urlsplit(self.gemini_base_url)):
            if url.scheme != "https" and url.hostname not in {"127.0.0.1", "localhost"}:
                raise ValueError("provider base URLs must use https://, because they receive keys")
        return self

    @model_validator(mode="after")
    def _check_provider_keys(self) -> Self:
        if self.provider_mode is ProviderMode.REAL:
            keys = {"GROQ_API_KEY": self.groq_api_key, "GEMINI_API_KEY": self.gemini_api_key}
            missing = [n for n, v in keys.items() if v is None or not v.get_secret_value().strip()]
            if missing:
                raise ValueError(f"TOMATO_PROVIDER_MODE=real requires {', '.join(missing)}")
        return self


class MetricsMcpSettings(BaseSettings):
    """For apps/metrics_mcp, which an MCP client starts on the operator's own machine."""

    model_config = SettingsConfigDict(
        env_prefix="TOMATO_", extra="ignore", hide_input_in_errors=True
    )

    control_url: str = Field(default="http://127.0.0.1:8080", min_length=1, max_length=500)
    metrics_reader_token: SecretStr = Field(min_length=32)
    billing_timezone: str = "Asia/Kolkata"
    mcp_timeout_seconds: float = Field(default=15, gt=0, le=120)

    @classmethod
    def settings_customise_sources(
        cls,
        settings_cls: type[BaseSettings],
        init_settings: PydanticBaseSettingsSource,
        env_settings: PydanticBaseSettingsSource,
        dotenv_settings: PydanticBaseSettingsSource,
        file_secret_settings: PydanticBaseSettingsSource,
    ) -> tuple[PydanticBaseSettingsSource, ...]:
        return init_settings, env_settings, SecretFiles(settings_cls), dotenv_settings

    @model_validator(mode="after")
    def _check(self) -> Self:
        url = urlsplit(self.control_url)
        if url.scheme not in ("http", "https") or not url.hostname:
            raise ValueError("TOMATO_CONTROL_URL must be an http:// or https:// address")
        if url.scheme != "https" and url.hostname not in {"127.0.0.1", "localhost", "::1"}:
            raise ValueError("TOMATO_CONTROL_URL must use https://, because it receives a token")
        try:
            ZoneInfo(self.billing_timezone)
        except (OSError, ValueError, LookupError):
            raise ValueError("TOMATO_BILLING_TIMEZONE is not a known time zone") from None
        return self
