"""Administrator limits: the most a client may set its own team's limits to

Revision ID: 0013
Revises: 0012

Only a new table, which the previous release never reads. A team without a row has never had a
limit changed from the client dashboard, and its current limits are the administrator's.
"""

import sqlalchemy as sa
from alembic import op

revision = "0013"
down_revision = "0012"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "team_limits",
        sa.Column("team_id", sa.Uuid(), sa.ForeignKey("teams.id"), primary_key=True),
        sa.Column("rpm", sa.Integer(), nullable=False),
        sa.Column("monthly_token_cap", sa.BigInteger(), nullable=True),
        sa.Column("monthly_budget_inr", sa.Numeric(20, 8), nullable=False),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
    )


def downgrade() -> None:
    op.drop_table("team_limits")
