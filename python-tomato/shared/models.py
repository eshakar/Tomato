"""Database tables. tests/test_migrations.py fails if these drift from the migrations."""

import uuid
from datetime import date, datetime
from decimal import Decimal
from typing import Any

from pgvector.sqlalchemy import Vector
from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    DateTime,
    ForeignKey,
    ForeignKeyConstraint,
    Identity,
    Index,
    Integer,
    LargeBinary,
    Numeric,
    SmallInteger,
    String,
    Text,
    UniqueConstraint,
    false,
    func,
    text,
    true,
)
from sqlalchemy.dialects.postgresql import ARRAY, JSONB
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


class Base(DeclarativeBase):
    pass


class Team(Base):
    __tablename__ = "teams"
    __table_args__ = (
        CheckConstraint(
            "kind IN ('standard', 'evaluator', 'eval_run', 'shadow')", name="ck_teams_kind"
        ),
        CheckConstraint(
            "kind <> 'evaluator' OR expires_at IS NOT NULL", name="ck_teams_evaluator_expires"
        ),
        CheckConstraint(
            "rpm >= 0 AND monthly_budget_inr >= 0 AND monthly_token_cap >= 0",
            name="ck_teams_limits",
        ),
        Index("ix_teams_kind_created_at", "kind", "created_at"),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    name: Mapped[str] = mapped_column(String(100))
    kind: Mapped[str] = mapped_column(String(16))
    # Only for the temporary team of an eval run: the team whose prompts it measures.
    owner_team_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("teams.id"))
    active: Mapped[bool] = mapped_column(default=True)
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # Rises by one with every change, so a request can record which settings applied to it.
    config_version: Mapped[int] = mapped_column(default=1)

    rpm: Mapped[int]
    monthly_token_cap: Mapped[int | None] = mapped_column(BigInteger)
    monthly_budget_inr: Mapped[Decimal] = mapped_column(Numeric(20, 8))
    route_strategy: Mapped[str] = mapped_column(String(16))
    allowed_models: Mapped[list[str]] = mapped_column(ARRAY(Text))
    cache_enabled: Mapped[bool]
    cache_ttl_seconds: Mapped[int]
    cache_similarity_threshold: Mapped[Decimal] = mapped_column(Numeric(4, 3))
    blocked_topics: Mapped[list[str]] = mapped_column(ARRAY(Text))

    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class ApiKey(Base):
    __tablename__ = "api_keys"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    team_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("teams.id"), index=True)
    prefix: Mapped[str] = mapped_column(String(16))
    key_hash: Mapped[bytes] = mapped_column(LargeBinary, unique=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    # The key stops working at this moment. In the future only during a rotation overlap.
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class AuditEntry(Base):
    """Append-only: a database trigger refuses updates and deletes."""

    __tablename__ = "audit_log"
    __table_args__ = (Index("ix_audit_log_team_id_id", "team_id", "id"),)

    id: Mapped[int] = mapped_column(BigInteger, Identity(always=True), primary_key=True)
    at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    actor: Mapped[str] = mapped_column(String(64))
    action: Mapped[str] = mapped_column(String(64))
    # No foreign key: history must outlive whatever it describes.
    team_id: Mapped[uuid.UUID | None]
    detail: Mapped[dict[str, Any]] = mapped_column(JSONB)


MONEY = Numeric(24, 12)


class SpendAccount(Base):
    """Running totals for one team, or for all evaluator teams together, in one month."""

    __tablename__ = "spend_accounts"
    __table_args__ = (
        CheckConstraint(
            "reserved_inr >= 0 AND reserved_tokens >= 0 AND spent_inr >= 0 AND spent_tokens >= 0",
            name="ck_spend_accounts_not_negative",
        ),
    )

    account_id: Mapped[uuid.UUID] = mapped_column(primary_key=True)
    provider_mode: Mapped[str] = mapped_column(String(16), primary_key=True)
    period: Mapped[date] = mapped_column(primary_key=True)
    reserved_inr: Mapped[Decimal] = mapped_column(MONEY)
    reserved_tokens: Mapped[int] = mapped_column(BigInteger)
    spent_inr: Mapped[Decimal] = mapped_column(MONEY)
    spent_tokens: Mapped[int] = mapped_column(BigInteger)


class AttemptFacts:
    """No foreign keys: spending history must outlive the team and key."""

    team_id: Mapped[uuid.UUID]
    key_id: Mapped[uuid.UUID]
    request_id: Mapped[str] = mapped_column(String(64))
    attempt: Mapped[int]  # 1 for a request's first provider call, then 2, 3...
    provider: Mapped[str] = mapped_column(String(32))
    model: Mapped[str] = mapped_column(String(200))
    provider_mode: Mapped[str] = mapped_column(String(16))
    period: Mapped[date]


class UsageAttempt(AttemptFacts, Base):
    """The current state of one provider call. shared/billing.py explains the states."""

    __tablename__ = "usage_attempts"
    __table_args__ = (
        CheckConstraint(
            "state IN ('reserved', 'pending', 'settled', 'released', 'estimated')",
            name="ck_usage_attempts_state",
        ),
        Index(
            "ix_usage_attempts_open",
            "review_at",
            postgresql_where=text("state IN ('reserved', 'pending')"),
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True)
    state: Mapped[str] = mapped_column(String(16))
    pooled: Mapped[bool]  # also counted against the evaluator teams' shared budget
    reserved_inr: Mapped[Decimal] = mapped_column(MONEY)
    reserved_tokens: Mapped[int] = mapped_column(BigInteger)
    rates: Mapped[dict[str, Any]] = mapped_column(JSONB)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    review_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class UsageEntry(AttemptFacts, Base):
    """Append-only: a database trigger refuses updates and deletes.

    Adding up hold_* gives what is reserved now, and adding up spend_* gives what was charged.
    """

    __tablename__ = "usage_ledger"
    __table_args__ = (
        UniqueConstraint("attempt_id", "entry", name="uq_usage_ledger_attempt_entry"),
        Index("ix_usage_ledger_team_id_id", "team_id", "id"),
        Index("ix_usage_ledger_request_id", "request_id"),
        Index("ix_usage_ledger_at", "at"),
    )

    id: Mapped[int] = mapped_column(BigInteger, Identity(always=True), primary_key=True)
    at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    entry: Mapped[str] = mapped_column(String(16))
    attempt_id: Mapped[uuid.UUID]
    hold_inr: Mapped[Decimal] = mapped_column(MONEY)
    hold_tokens: Mapped[int] = mapped_column(BigInteger)
    spend_inr: Mapped[Decimal] = mapped_column(MONEY)
    spend_tokens: Mapped[int] = mapped_column(BigInteger)
    # Exactly what the provider reported. Empty when it reported nothing.
    input_tokens: Mapped[int | None] = mapped_column(BigInteger)
    cached_input_tokens: Mapped[int | None] = mapped_column(BigInteger)
    cache_write_tokens: Mapped[int | None] = mapped_column(BigInteger)
    output_tokens: Mapped[int | None] = mapped_column(BigInteger)
    reasoning_tokens: Mapped[int | None] = mapped_column(BigInteger)
    reason: Mapped[str | None] = mapped_column(String(32))


class RequestTrace(Base):
    """What happened to one chat request. shared/traces.py describes the fields.

    No foreign keys: a trace must still fit after its team or key has gone. Amounts here are what
    was known when the request ended. The ledger is the authority on spending.
    """

    __tablename__ = "request_traces"
    __table_args__ = (
        UniqueConstraint("request_id", name="uq_request_traces_request_id"),
        Index("ix_request_traces_started_at_id", "started_at", "id"),
        Index("ix_request_traces_team_id_started_at_id", "team_id", "started_at", "id"),
        Index(
            "ix_request_traces_agent_run_id",
            "agent_run_id",
            postgresql_where=text("agent_run_id IS NOT NULL"),
        ),
        Index(
            "ix_request_traces_experiment_id",
            "experiment_id",
            "variant",
            postgresql_where=text("experiment_id IS NOT NULL"),
        ),
    )

    id: Mapped[int] = mapped_column(BigInteger, Identity(always=True), primary_key=True)
    request_id: Mapped[str] = mapped_column(String(64))
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    stored_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    provider_mode: Mapped[str] = mapped_column(String(32))
    team_id: Mapped[uuid.UUID | None]
    key_id: Mapped[uuid.UUID | None]
    key_prefix: Mapped[str | None] = mapped_column(String(32))
    status: Mapped[int]
    outcome: Mapped[str] = mapped_column(String(16))
    error_code: Mapped[str | None] = mapped_column(String(64))
    streamed: Mapped[bool | None]
    first_token_ms: Mapped[int | None]
    total_ms: Mapped[int]
    requested_model: Mapped[str | None] = mapped_column(String(200))
    strategy: Mapped[str | None] = mapped_column(String(32))
    chaos: Mapped[str | None] = mapped_column(String(32))
    provider: Mapped[str | None] = mapped_column(String(32))
    model: Mapped[str | None] = mapped_column(String(200))
    prompt_version: Mapped[str | None] = mapped_column(String(200))
    fallback: Mapped[bool]
    repair: Mapped[str] = mapped_column(String(16))
    input_tokens: Mapped[int] = mapped_column(BigInteger)
    output_tokens: Mapped[int] = mapped_column(BigInteger)
    cost_inr: Mapped[Decimal] = mapped_column(MONEY)
    billing: Mapped[str] = mapped_column(String(16))
    cache_result: Mapped[str | None] = mapped_column(String(32))
    cache_reason: Mapped[str | None] = mapped_column(String(32))
    cache_similarity: Mapped[float | None]
    shared_rate_limit: Mapped[bool | None]
    redactions: Mapped[dict[str, Any]] = mapped_column(JSONB)
    agent_run_id: Mapped[uuid.UUID | None]
    agent_step: Mapped[int | None]
    decision: Mapped[dict[str, Any]] = mapped_column(JSONB)
    attempts: Mapped[list[dict[str, Any]]] = mapped_column(JSONB)
    experiment_id: Mapped[uuid.UUID | None]
    variant: Mapped[str | None] = mapped_column(String(32))
    experiment_unit: Mapped[str | None] = mapped_column(String(16))  # a pseudonym, never a session
    finish_reason: Mapped[str | None] = mapped_column(String(32))
    model_refusal: Mapped[bool] = mapped_column(server_default=false())


class Prompt(Base):
    """A name with versions. `active_version` is what requests get when they ask for none."""

    __tablename__ = "prompts"
    __table_args__ = (
        UniqueConstraint("team_id", "name", name="uq_prompts_team_id_name"),
        ForeignKeyConstraint(
            ["id", "active_version"],
            ["prompt_versions.prompt_id", "prompt_versions.number"],
            name="fk_prompts_active_version",
            use_alter=True,
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    team_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("teams.id"))
    name: Mapped[str] = mapped_column(String(63))
    description: Mapped[str] = mapped_column(Text)
    active_version: Mapped[int | None]
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class PromptVersion(Base):
    """Append-only: a database trigger refuses updates and deletes."""

    __tablename__ = "prompt_versions"

    prompt_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("prompts.id"), primary_key=True)
    number: Mapped[int] = mapped_column(primary_key=True, autoincrement=False)
    messages: Mapped[list[dict[str, Any]]] = mapped_column(JSONB)
    variables: Mapped[dict[str, Any]] = mapped_column(JSONB)
    note: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class Experiment(Base):
    """A split of one prompt's requests between fixed versions. shared/experiments.py assigns."""

    __tablename__ = "experiments"
    __table_args__ = (
        CheckConstraint("status IN ('running', 'rolled_back')", name="ck_experiments_status"),
        UniqueConstraint("prompt_id", "name", name="uq_experiments_prompt_id_name"),
        Index(
            "uq_experiments_running",
            "prompt_id",
            unique=True,
            postgresql_where=text("status = 'running'"),
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    team_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("teams.id"))
    prompt_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("prompts.id"))
    name: Mapped[str] = mapped_column(String(63))
    note: Mapped[str] = mapped_column(Text)
    salt: Mapped[bytes] = mapped_column(LargeBinary(16))
    variants: Mapped[list[dict[str, Any]]] = mapped_column(JSONB)
    status: Mapped[str] = mapped_column(String(16))
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    started_by: Mapped[str] = mapped_column(String(64))
    ended_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    ended_by: Mapped[str | None] = mapped_column(String(64))
    end_note: Mapped[str | None] = mapped_column(Text)


class RequestFeedback(Base):
    """What the caller said about one request in an experiment. No text, only an outcome."""

    __tablename__ = "request_feedback"
    __table_args__ = (
        CheckConstraint("outcome IN ('success', 'failure')", name="ck_request_feedback_outcome"),
        CheckConstraint(
            "score IS NULL OR (score >= 0 AND score <= 1)", name="ck_request_feedback_score"
        ),
        Index("ix_request_feedback_experiment_id", "experiment_id", "variant"),
    )

    request_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    team_id: Mapped[uuid.UUID]
    experiment_id: Mapped[uuid.UUID]
    variant: Mapped[str] = mapped_column(String(32))
    outcome: Mapped[str] = mapped_column(String(16))
    score: Mapped[float | None]
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class ShadowConfig(Base):
    """A team's shadow traffic. Its budget is the shadow team's, so production never pays for it."""

    __tablename__ = "shadow_configs"
    __table_args__ = (
        CheckConstraint(
            "sample_rate > 0 AND sample_rate <= 1", name="ck_shadow_configs_sample_rate"
        ),
    )

    team_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("teams.id"), primary_key=True)
    shadow_team_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("teams.id"), unique=True)
    model: Mapped[str] = mapped_column(String(200))
    sample_rate: Mapped[float]
    enabled: Mapped[bool]
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_by: Mapped[str] = mapped_column(String(64))


class ShadowResult(Base):
    """One production answer and its shadow copy, as numbers only. Costs are in the ledger."""

    __tablename__ = "shadow_results"
    __table_args__ = (
        CheckConstraint(
            "status IN ('answered', 'failed', 'over_budget', 'paused', 'unsupported')",
            name="ck_shadow_results_status",
        ),
        UniqueConstraint("shadow_request_id", name="shadow_results_shadow_request_id_key"),
        Index("ix_shadow_results_team_id_at", "team_id", "at"),
        Index("ix_shadow_results_at", "at"),
    )

    id: Mapped[int] = mapped_column(BigInteger, Identity(always=True), primary_key=True)
    team_id: Mapped[uuid.UUID]
    shadow_team_id: Mapped[uuid.UUID]
    request_id: Mapped[str] = mapped_column(String(64))
    shadow_request_id: Mapped[str] = mapped_column(String(64))
    at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    provider_mode: Mapped[str] = mapped_column(String(16))
    production_model: Mapped[str] = mapped_column(String(200))
    shadow_model: Mapped[str] = mapped_column(String(200))
    status: Mapped[str] = mapped_column(String(16))
    error_code: Mapped[str | None] = mapped_column(String(64))
    streamed: Mapped[bool]
    production_ms: Mapped[int]
    shadow_ms: Mapped[int | None]
    similarity: Mapped[float | None]
    schema_asked: Mapped[bool]
    production_valid: Mapped[bool | None]
    shadow_valid: Mapped[bool | None]
    production_refusal: Mapped[bool]
    shadow_refusal: Mapped[bool | None]
    shadow_finish_reason: Mapped[str | None] = mapped_column(String(32))
    production_chars: Mapped[int]
    shadow_chars: Mapped[int | None]


class PromptRelease(Base):
    """Every change of an active version. Append-only."""

    __tablename__ = "prompt_releases"
    __table_args__ = (Index("ix_prompt_releases_prompt_id_id", "prompt_id", "id"),)

    id: Mapped[int] = mapped_column(BigInteger, Identity(always=True), primary_key=True)
    prompt_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("prompts.id"))
    at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    actor: Mapped[str] = mapped_column(String(64))
    action: Mapped[str] = mapped_column(String(16))  # promoted or rolled_back
    version: Mapped[int]
    previous: Mapped[int | None]


class EvalDataset(Base):
    """One version of a set of labelled cases. A change makes a new version. Append-only."""

    __tablename__ = "eval_datasets"
    __table_args__ = (
        UniqueConstraint("team_id", "name", "version", name="uq_eval_datasets_team_name_version"),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    team_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("teams.id"))
    name: Mapped[str] = mapped_column(String(63))
    version: Mapped[int]
    labels: Mapped[list[str]] = mapped_column(ARRAY(Text))
    note: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class EvalCase(Base):
    __tablename__ = "eval_cases"

    dataset_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("eval_datasets.id"), primary_key=True)
    case_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    variables: Mapped[dict[str, Any]] = mapped_column(JSONB)
    expected: Mapped[str] = mapped_column(String(64))


class EvalRun(Base):
    """A job for the eval worker. shared/evals.py explains the states."""

    __tablename__ = "eval_runs"
    __table_args__ = (
        CheckConstraint(
            "status IN ('queued', 'running', 'finished', 'cancelled', 'failed')",
            name="ck_eval_runs_status",
        ),
        UniqueConstraint("team_id", "idempotency_key", name="uq_eval_runs_team_idempotency_key"),
        Index("ix_eval_runs_team_id_created_at", "team_id", "created_at"),
        Index(
            "ix_eval_runs_open",
            "created_at",
            postgresql_where=text("status IN ('queued', 'running')"),
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    team_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("teams.id"))
    prompt_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("prompts.id"))
    dataset_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("eval_datasets.id"))
    prompt_versions: Mapped[list[int]] = mapped_column(ARRAY(Integer))
    models: Mapped[list[str]] = mapped_column(ARRAY(Text))
    max_output_tokens: Mapped[int]
    provider_mode: Mapped[str] = mapped_column(String(16))
    budget_inr: Mapped[Decimal] = mapped_column(Numeric(20, 8))
    estimate: Mapped[dict[str, Any]] = mapped_column(JSONB)  # as shown before the run started
    idempotency_key: Mapped[str | None] = mapped_column(String(100))
    status: Mapped[str] = mapped_column(String(16))
    cancel_requested: Mapped[bool]
    problem: Mapped[str | None] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # Whose budget and key the calls use. Set when a worker first takes the run.
    identity_team_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("teams.id"))
    # The worker that holds the run, and until when. Another one may take over after that.
    lease_owner: Mapped[str | None] = mapped_column(String(64))
    lease_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    starts: Mapped[int]


class EvalResult(Base):
    """One case for one prompt version and model. Its key makes repeating a case harmless."""

    __tablename__ = "eval_results"
    __table_args__ = (
        CheckConstraint(
            "status IN ('pending', 'answered', 'failed', 'skipped')", name="ck_eval_results_status"
        ),
    )

    run_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("eval_runs.id"), primary_key=True)
    prompt_version: Mapped[int] = mapped_column(primary_key=True, autoincrement=False)
    model: Mapped[str] = mapped_column(String(200), primary_key=True)
    case_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    expected: Mapped[str] = mapped_column(String(64))
    status: Mapped[str] = mapped_column(String(16))
    actual: Mapped[str | None] = mapped_column(String(64))  # empty if it was not a known label
    correct: Mapped[bool]
    reply: Mapped[str | None] = mapped_column(Text)  # the start of it, redacted
    error_code: Mapped[str | None] = mapped_column(String(64))
    tries: Mapped[int]
    request_ids: Mapped[list[str]] = mapped_column(ARRAY(Text))  # links to traces and the ledger
    latency_ms: Mapped[int | None]
    input_tokens: Mapped[int | None] = mapped_column(BigInteger)
    output_tokens: Mapped[int | None] = mapped_column(BigInteger)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class TeamLimits(Base):
    """The limits an administrator last set. A client may lower its own team's limits, and raise
    them again, but never above these. No row: the team's current limits are these."""

    __tablename__ = "team_limits"

    team_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("teams.id"), primary_key=True)
    rpm: Mapped[int]
    monthly_token_cap: Mapped[int | None] = mapped_column(BigInteger)
    monthly_budget_inr: Mapped[Decimal] = mapped_column(Numeric(20, 8))
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )


class SpendAlertSettings(Base):
    """A team's spend alerts: up to three thresholds, in percent of its monthly budget, and the
    webhook they go to. `enabled` is the administrator's switch. The secret signs each alert and
    is shown to the team once."""

    __tablename__ = "spend_alert_settings"

    team_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("teams.id"), primary_key=True)
    thresholds: Mapped[list[int]] = mapped_column(
        ARRAY(SmallInteger), server_default=text("'{}'::smallint[]")
    )
    webhook_url: Mapped[str | None] = mapped_column(Text)
    signing_secret: Mapped[str | None] = mapped_column(Text)
    enabled: Mapped[bool] = mapped_column(server_default=true())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )


class SpendAlert(Base):
    """One crossing of a threshold in one month, or a test, and its delivery. The partial unique
    index makes each threshold fire at most once a month per team."""

    __tablename__ = "spend_alerts"
    __table_args__ = (
        Index(
            "uq_spend_alerts_once",
            "team_id",
            "period",
            "threshold",
            unique=True,
            postgresql_where=text("NOT test"),
        ),
        Index("ix_spend_alerts_due", "state", "next_attempt_at"),
        Index("ix_spend_alerts_team_id_created_at", "team_id", "created_at"),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True)
    team_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("teams.id"))
    period: Mapped[date]
    threshold: Mapped[int | None] = mapped_column(SmallInteger)
    test: Mapped[bool] = mapped_column(server_default=false())
    spent_inr: Mapped[Decimal] = mapped_column(MONEY)
    budget_inr: Mapped[Decimal] = mapped_column(MONEY)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    state: Mapped[str] = mapped_column(String(16), server_default="pending")  # delivered, failed
    attempts: Mapped[int] = mapped_column(server_default="0")
    next_attempt_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    last_result: Mapped[str | None] = mapped_column(String(64))  # a status or error kind only
    delivered_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class ClientSession(Base):
    """A team signed in to the client dashboard with one of its keys. Read-only. The cookie's
    value is stored only as a hash, and the session ends when its key is revoked."""

    __tablename__ = "client_sessions"
    __table_args__ = (Index("ix_client_sessions_expires_at", "expires_at"),)

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    token_hash: Mapped[bytes] = mapped_column(LargeBinary(32), unique=True)
    team_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("teams.id"))
    key_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("api_keys.id"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class AdminSession(Base):
    """Someone signed in to the console. The cookie's value is stored only as a hash."""

    __tablename__ = "admin_sessions"
    __table_args__ = (Index("ix_admin_sessions_expires_at", "expires_at"),)

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    token_hash: Mapped[bytes] = mapped_column(LargeBinary(32), unique=True)
    name: Mapped[str] = mapped_column(String(40))
    read_only: Mapped[bool]
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class RefundCustomer(Base):
    """An invented customer, signed in with a token that is stored only as a hash."""

    __tablename__ = "refund_customers"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    name: Mapped[str] = mapped_column(String(100))
    token_hash: Mapped[bytes] = mapped_column(LargeBinary(32), unique=True)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class RefundOrder(Base):
    """A mock order. Whether it was refunded is not stored here: `refunds` says so."""

    __tablename__ = "refund_orders"
    __table_args__ = (
        CheckConstraint("price_inr > 0", name="ck_refund_orders_price"),
        CheckConstraint(
            "status IN ('processing', 'shipped', 'delivered', 'cancelled')",
            name="ck_refund_orders_status",
        ),
        Index("ix_refund_orders_customer_id", "customer_id"),
    )

    id: Mapped[str] = mapped_column(String(16), primary_key=True)
    customer_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("refund_customers.id"))
    item: Mapped[str] = mapped_column(String(200))
    price_inr: Mapped[Decimal] = mapped_column(Numeric(12, 2))
    status: Mapped[str] = mapped_column(String(16))
    delivered_on: Mapped[date | None]
    final_sale: Mapped[bool]
    note: Mapped[str] = mapped_column(Text)  # untrusted: couriers and customers write here
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class RefundConversation(Base):
    __tablename__ = "refund_conversations"
    __table_args__ = (Index("ix_refund_conversations_customer_id", "customer_id"),)

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    customer_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("refund_customers.id"))
    messages: Mapped[list[dict[str, Any]]] = mapped_column(JSONB)  # redacted
    checks: Mapped[dict[str, Any]] = mapped_column(JSONB)  # the last eligibility check per order
    turns: Mapped[int]
    steps: Mapped[int]
    # Set while the assistant answers, so two turns cannot overlap.
    busy_token: Mapped[uuid.UUID | None]
    busy_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class RefundStep(Base):
    """The timeline: codes and ids only."""

    __tablename__ = "refund_steps"
    __table_args__ = (Index("ix_refund_steps_conversation_id_id", "conversation_id", "id"),)

    id: Mapped[int] = mapped_column(BigInteger, Identity(always=True), primary_key=True)
    conversation_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("refund_conversations.id"))
    at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    turn: Mapped[int]
    step: Mapped[int]
    kind: Mapped[str] = mapped_column(String(16))
    name: Mapped[str] = mapped_column(String(200))
    outcome: Mapped[str] = mapped_column(String(64))
    order_id: Mapped[str | None] = mapped_column(String(16))
    request_id: Mapped[str | None] = mapped_column(String(64))
    prompt_version: Mapped[str | None] = mapped_column(String(200))
    duration_ms: Mapped[int]


class RefundProposal(Base):
    """A refund that waits for the customer. Its id is the idempotency key of the refund."""

    __tablename__ = "refund_proposals"
    __table_args__ = (
        CheckConstraint(
            "status IN ('open', 'confirmed', 'declined', 'replaced', 'refused')",
            name="ck_refund_proposals_status",
        ),
        Index(
            "uq_refund_proposals_open_order",
            "order_id",
            unique=True,
            postgresql_where=text("status = 'open'"),
        ),
        Index("ix_refund_proposals_conversation_id", "conversation_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    conversation_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("refund_conversations.id"))
    order_id: Mapped[str] = mapped_column(ForeignKey("refund_orders.id"))
    amount_inr: Mapped[Decimal] = mapped_column(Numeric(12, 2))
    reason: Mapped[str] = mapped_column(String(16))
    used: Mapped[bool | None]
    status: Mapped[str] = mapped_column(String(16))
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class Refund(Base):
    """A mock refund. Append-only, and at most one for an order and for a proposal."""

    __tablename__ = "refunds"
    __table_args__ = (Index("ix_refunds_customer_id", "customer_id"),)

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    order_id: Mapped[str] = mapped_column(ForeignKey("refund_orders.id"), unique=True)
    proposal_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("refund_proposals.id"), unique=True)
    customer_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("refund_customers.id"))
    amount_inr: Mapped[Decimal] = mapped_column(Numeric(12, 2))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class RefundEscalation(Base):
    """A request for a person, at most one per conversation."""

    __tablename__ = "refund_escalations"

    conversation_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("refund_conversations.id"), primary_key=True
    )
    order_id: Mapped[str | None] = mapped_column(ForeignKey("refund_orders.id"))
    topic: Mapped[str] = mapped_column(String(32))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class CacheEntry(Base):
    """One question and its answer. `scope` is a digest of everything else that must be equal."""

    __tablename__ = "cache_entries"
    __table_args__ = (
        UniqueConstraint(
            "team_id", "scope", "question_hash", name="uq_cache_entries_team_scope_question"
        ),
        Index("ix_cache_entries_expires_at", "expires_at"),
    )

    id: Mapped[int] = mapped_column(BigInteger, Identity(always=True), primary_key=True)
    team_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("teams.id"))
    scope: Mapped[bytes]
    question_hash: Mapped[bytes]
    model: Mapped[str] = mapped_column(String(200))
    question: Mapped[str] = mapped_column(Text)
    answer: Mapped[str] = mapped_column(Text)
    embedding: Mapped[Any] = mapped_column(Vector(384))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class CacheCount(Base):
    """How many of a team's requests had each cache result, per UTC day."""

    __tablename__ = "cache_counts"

    team_id: Mapped[uuid.UUID] = mapped_column(primary_key=True)
    day: Mapped[date] = mapped_column(primary_key=True)
    result: Mapped[str] = mapped_column(String(16), primary_key=True)
    reason: Mapped[str] = mapped_column(String(32), primary_key=True)
    count: Mapped[int] = mapped_column(BigInteger)
