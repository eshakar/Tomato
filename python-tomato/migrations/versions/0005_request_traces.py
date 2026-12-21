"""Request traces, and ledger indexes for looking up a request and adding up a date range

Revision ID: 0005
Revises: 0004
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "0005"
down_revision = "0004"
branch_labels = None
depends_on = None

TIMESTAMP = sa.DateTime(timezone=True)
MONEY = sa.Numeric(24, 12)


def upgrade() -> None:
    op.create_table(
        "request_traces",
        sa.Column("id", sa.BigInteger(), sa.Identity(always=True), primary_key=True),
        sa.Column("request_id", sa.String(64), nullable=False),
        sa.Column("started_at", TIMESTAMP, nullable=False),
        sa.Column("stored_at", TIMESTAMP, nullable=False, server_default=sa.func.now()),
        sa.Column("provider_mode", sa.String(32), nullable=False),
        sa.Column("team_id", sa.Uuid()),
        sa.Column("key_id", sa.Uuid()),
        sa.Column("key_prefix", sa.String(32)),
        sa.Column("status", sa.Integer(), nullable=False),
        sa.Column("outcome", sa.String(16), nullable=False),
        sa.Column("error_code", sa.String(64)),
        sa.Column("streamed", sa.Boolean()),
        sa.Column("first_token_ms", sa.Integer()),
        sa.Column("total_ms", sa.Integer(), nullable=False),
        sa.Column("requested_model", sa.String(200)),
        sa.Column("strategy", sa.String(32)),
        sa.Column("chaos", sa.String(32)),
        sa.Column("provider", sa.String(32)),
        sa.Column("model", sa.String(200)),
        sa.Column("prompt_version", sa.String(200)),
        sa.Column("fallback", sa.Boolean(), nullable=False),
        sa.Column("repair", sa.String(16), nullable=False),
        sa.Column("input_tokens", sa.BigInteger(), nullable=False),
        sa.Column("output_tokens", sa.BigInteger(), nullable=False),
        sa.Column("cost_inr", MONEY, nullable=False),
        sa.Column("billing", sa.String(16), nullable=False),
        sa.Column("cache_result", sa.String(32)),
        sa.Column("cache_reason", sa.String(32)),
        sa.Column("cache_similarity", sa.Float()),
        sa.Column("shared_rate_limit", sa.Boolean()),
        sa.Column("redactions", JSONB(), nullable=False),
        sa.Column("agent_run_id", sa.Uuid()),
        sa.Column("agent_step", sa.Integer()),
        sa.Column("decision", JSONB(), nullable=False),
        sa.Column("attempts", JSONB(), nullable=False),
        sa.UniqueConstraint("request_id", name="uq_request_traces_request_id"),
    )
    op.create_index("ix_request_traces_started_at_id", "request_traces", ["started_at", "id"])
    op.create_index(
        "ix_request_traces_team_id_started_at_id", "request_traces", ["team_id", "started_at", "id"]
    )
    op.create_index(
        "ix_request_traces_agent_run_id",
        "request_traces",
        ["agent_run_id"],
        postgresql_where=sa.text("agent_run_id IS NOT NULL"),
    )
    op.create_index("ix_usage_ledger_request_id", "usage_ledger", ["request_id"])
    op.create_index("ix_usage_ledger_at", "usage_ledger", ["at"])


def downgrade() -> None:
    op.drop_index("ix_usage_ledger_at", "usage_ledger")
    op.drop_index("ix_usage_ledger_request_id", "usage_ledger")
    op.drop_table("request_traces")
