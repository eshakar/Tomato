"""Shadow traffic: per-team settings, a budget team, and paired results without any text

Revision ID: 0011
Revises: 0010

The previous release keeps working on this schema: it never reads the new tables, and it lists
teams by kind, so it never meets a shadow team. Only asking it for a shadow team's own ID fails,
because it does not know the kind.
"""

import sqlalchemy as sa
from alembic import op

revision = "0011"
down_revision = "0010"
branch_labels = None
depends_on = None

TIMESTAMP = sa.DateTime(timezone=True)
STATUSES = "'answered', 'failed', 'over_budget', 'paused', 'unsupported'"


def _team_kinds(kinds: str) -> None:
    op.drop_constraint("ck_teams_kind", "teams", type_="check")
    op.create_check_constraint("ck_teams_kind", "teams", f"kind IN ({kinds})")


def upgrade() -> None:
    _team_kinds("'standard', 'evaluator', 'eval_run', 'shadow'")
    op.create_table(
        "shadow_configs",
        sa.Column("team_id", sa.Uuid(), sa.ForeignKey("teams.id"), primary_key=True),
        sa.Column(
            "shadow_team_id", sa.Uuid(), sa.ForeignKey("teams.id"), nullable=False, unique=True
        ),
        sa.Column("model", sa.String(200), nullable=False),
        sa.Column("sample_rate", sa.Float(), nullable=False),
        sa.Column("enabled", sa.Boolean(), nullable=False),
        sa.Column("updated_at", TIMESTAMP, nullable=False, server_default=sa.func.now()),
        sa.Column("updated_by", sa.String(64), nullable=False),
        sa.CheckConstraint(
            "sample_rate > 0 AND sample_rate <= 1", name="ck_shadow_configs_sample_rate"
        ),
    )
    op.execute(
        "CREATE TRIGGER shadow_configs_notify_config "
        "AFTER INSERT OR UPDATE OR DELETE ON shadow_configs "
        "FOR EACH ROW EXECUTE FUNCTION tomato_notify_config('team_id')"
    )
    # No foreign keys and no text: like a trace, a result outlives its team and holds no words.
    op.create_table(
        "shadow_results",
        sa.Column("id", sa.BigInteger(), sa.Identity(always=True), primary_key=True),
        sa.Column("team_id", sa.Uuid(), nullable=False),
        sa.Column("shadow_team_id", sa.Uuid(), nullable=False),
        sa.Column("request_id", sa.String(64), nullable=False),
        sa.Column("shadow_request_id", sa.String(64), nullable=False, unique=True),
        sa.Column("at", TIMESTAMP, nullable=False, server_default=sa.func.now()),
        sa.Column("provider_mode", sa.String(16), nullable=False),
        sa.Column("production_model", sa.String(200), nullable=False),
        sa.Column("shadow_model", sa.String(200), nullable=False),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("error_code", sa.String(64)),
        sa.Column("streamed", sa.Boolean(), nullable=False),
        sa.Column("production_ms", sa.Integer(), nullable=False),
        sa.Column("shadow_ms", sa.Integer()),
        sa.Column("similarity", sa.Float()),
        sa.Column("schema_asked", sa.Boolean(), nullable=False),
        sa.Column("production_valid", sa.Boolean()),
        sa.Column("shadow_valid", sa.Boolean()),
        sa.Column("production_refusal", sa.Boolean(), nullable=False),
        sa.Column("shadow_refusal", sa.Boolean()),
        sa.Column("shadow_finish_reason", sa.String(32)),
        sa.Column("production_chars", sa.Integer(), nullable=False),
        sa.Column("shadow_chars", sa.Integer()),
        sa.CheckConstraint(f"status IN ({STATUSES})", name="ck_shadow_results_status"),
    )
    op.create_index("ix_shadow_results_team_id_at", "shadow_results", ["team_id", "at"])
    op.create_index("ix_shadow_results_at", "shadow_results", ["at"])


def downgrade() -> None:
    op.drop_table("shadow_results")
    op.drop_table("shadow_configs")
    # The ledger keeps their spending. The older constraint has no word for these teams.
    op.execute("UPDATE teams SET kind = 'standard', active = false WHERE kind = 'shadow'")
    _team_kinds("'standard', 'evaluator', 'eval_run'")
