"""Spend alerts: each team's thresholds and webhook, and every alert with its delivery

Revision ID: 0014
Revises: 0013

Only new tables, which the previous release never reads. The partial unique index makes each
threshold fire at most once a month per team; tests are not limited.
"""

import sqlalchemy as sa
from alembic import op

revision = "0014"
down_revision = "0013"
branch_labels = None
depends_on = None

MONEY = sa.Numeric(24, 12)


def upgrade() -> None:
    op.create_table(
        "spend_alert_settings",
        sa.Column("team_id", sa.Uuid(), sa.ForeignKey("teams.id"), primary_key=True),
        sa.Column(
            "thresholds",
            sa.dialects.postgresql.ARRAY(sa.SmallInteger()),
            nullable=False,
            server_default=sa.text("'{}'::smallint[]"),
        ),
        sa.Column("webhook_url", sa.Text(), nullable=True),
        sa.Column("signing_secret", sa.Text(), nullable=True),
        sa.Column("enabled", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
    )
    op.create_table(
        "spend_alerts",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("team_id", sa.Uuid(), sa.ForeignKey("teams.id"), nullable=False),
        sa.Column("period", sa.Date(), nullable=False),
        sa.Column("threshold", sa.SmallInteger(), nullable=True),
        sa.Column("test", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("spent_inr", MONEY, nullable=False),
        sa.Column("budget_inr", MONEY, nullable=False),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.Column("state", sa.String(16), nullable=False, server_default="pending"),
        sa.Column("attempts", sa.Integer(), nullable=False, server_default="0"),
        sa.Column(
            "next_attempt_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.Column("last_result", sa.String(64), nullable=True),
        sa.Column("delivered_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.create_index(
        "uq_spend_alerts_once",
        "spend_alerts",
        ["team_id", "period", "threshold"],
        unique=True,
        postgresql_where=sa.text("NOT test"),
    )
    op.create_index("ix_spend_alerts_due", "spend_alerts", ["state", "next_attempt_at"])
    op.create_index("ix_spend_alerts_team_id_created_at", "spend_alerts", ["team_id", "created_at"])


def downgrade() -> None:
    op.drop_table("spend_alerts")
    op.drop_table("spend_alert_settings")
