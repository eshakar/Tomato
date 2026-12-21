"""Database tables. tests/test_migrations.py fails if these drift from the migrations."""

import uuid
from datetime import datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Identity,
    Index,
    LargeBinary,
    Numeric,
    String,
    Text,
    func,
)
from sqlalchemy.dialects.postgresql import ARRAY, JSONB
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


class Base(DeclarativeBase):
    pass


class Team(Base):
    __tablename__ = "teams"
    __table_args__ = (
        CheckConstraint("kind IN ('standard', 'evaluator')", name="ck_teams_kind"),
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
