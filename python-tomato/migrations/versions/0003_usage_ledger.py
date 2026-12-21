"""Monthly spending accounts, provider call attempts and the usage ledger

Revision ID: 0003
Revises: 0002
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0003"
down_revision = "0002"
branch_labels = None
depends_on = None

TIMESTAMP = sa.DateTime(timezone=True)
MONEY = sa.Numeric(24, 12)


def _facts() -> list[sa.Column[object]]:
    return [
        sa.Column("team_id", sa.Uuid(), nullable=False),
        sa.Column("key_id", sa.Uuid(), nullable=False),
        sa.Column("request_id", sa.String(64), nullable=False),
        sa.Column("attempt", sa.Integer(), nullable=False),
        sa.Column("provider", sa.String(32), nullable=False),
        sa.Column("model", sa.String(200), nullable=False),
        sa.Column("provider_mode", sa.String(16), nullable=False),
        sa.Column("period", sa.Date(), nullable=False),
    ]


def upgrade() -> None:
    op.create_table(
        "spend_accounts",
        sa.Column("account_id", sa.Uuid(), primary_key=True),
        sa.Column("provider_mode", sa.String(16), primary_key=True),
        sa.Column("period", sa.Date(), primary_key=True),
        sa.Column("reserved_inr", MONEY, nullable=False),
        sa.Column("reserved_tokens", sa.BigInteger(), nullable=False),
        sa.Column("spent_inr", MONEY, nullable=False),
        sa.Column("spent_tokens", sa.BigInteger(), nullable=False),
        sa.CheckConstraint(
            "reserved_inr >= 0 AND reserved_tokens >= 0 AND spent_inr >= 0 AND spent_tokens >= 0",
            name="ck_spend_accounts_not_negative",
        ),
    )
    op.create_table(
        "usage_attempts",
        sa.Column("id", sa.Uuid(), primary_key=True),
        *_facts(),
        sa.Column("state", sa.String(16), nullable=False),
        sa.Column("pooled", sa.Boolean(), nullable=False),
        sa.Column("reserved_inr", MONEY, nullable=False),
        sa.Column("reserved_tokens", sa.BigInteger(), nullable=False),
        sa.Column("rates", postgresql.JSONB(), nullable=False),
        sa.Column("created_at", TIMESTAMP, nullable=False),
        sa.Column("review_at", TIMESTAMP, nullable=False),
        sa.CheckConstraint(
            "state IN ('reserved', 'pending', 'settled', 'released', 'estimated')",
            name="ck_usage_attempts_state",
        ),
    )
    op.create_index(
        "ix_usage_attempts_open",
        "usage_attempts",
        ["review_at"],
        postgresql_where=sa.text("state IN ('reserved', 'pending')"),
    )
    op.create_table(
        "usage_ledger",
        sa.Column("id", sa.BigInteger(), sa.Identity(always=True), primary_key=True),
        sa.Column("at", TIMESTAMP, nullable=False),
        sa.Column("entry", sa.String(16), nullable=False),
        sa.Column("attempt_id", sa.Uuid(), nullable=False),
        *_facts(),
        sa.Column("hold_inr", MONEY, nullable=False),
        sa.Column("hold_tokens", sa.BigInteger(), nullable=False),
        sa.Column("spend_inr", MONEY, nullable=False),
        sa.Column("spend_tokens", sa.BigInteger(), nullable=False),
        sa.Column("input_tokens", sa.BigInteger()),
        sa.Column("cached_input_tokens", sa.BigInteger()),
        sa.Column("cache_write_tokens", sa.BigInteger()),
        sa.Column("output_tokens", sa.BigInteger()),
        sa.Column("reasoning_tokens", sa.BigInteger()),
        sa.Column("reason", sa.String(32)),
        # A second settlement cannot be written, whatever the code does.
        sa.UniqueConstraint("attempt_id", "entry", name="uq_usage_ledger_attempt_entry"),
    )
    op.create_index("ix_usage_ledger_team_id_id", "usage_ledger", ["team_id", "id"])
    op.execute(
        "CREATE TRIGGER usage_ledger_append_only BEFORE UPDATE OR DELETE ON usage_ledger "
        "FOR EACH ROW EXECUTE FUNCTION tomato_refuse_change()"
    )


def downgrade() -> None:
    op.drop_table("usage_ledger")
    op.drop_table("usage_attempts")
    op.drop_table("spend_accounts")
