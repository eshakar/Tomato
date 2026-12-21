"""Teams, API keys, audit log and change notifications

Revision ID: 0002
Revises: 0001
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0002"
down_revision = "0001"
branch_labels = None
depends_on = None

TIMESTAMP = sa.DateTime(timezone=True)


def upgrade() -> None:
    op.create_table(
        "teams",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("name", sa.String(100), nullable=False),
        sa.Column("kind", sa.String(16), nullable=False),
        sa.Column("active", sa.Boolean(), nullable=False),
        sa.Column("expires_at", TIMESTAMP),
        sa.Column("config_version", sa.Integer(), nullable=False),
        sa.Column("rpm", sa.Integer(), nullable=False),
        sa.Column("monthly_token_cap", sa.BigInteger()),
        sa.Column("monthly_budget_inr", sa.Numeric(20, 8), nullable=False),
        sa.Column("route_strategy", sa.String(16), nullable=False),
        sa.Column("allowed_models", postgresql.ARRAY(sa.Text()), nullable=False),
        sa.Column("cache_enabled", sa.Boolean(), nullable=False),
        sa.Column("cache_ttl_seconds", sa.Integer(), nullable=False),
        sa.Column("cache_similarity_threshold", sa.Numeric(4, 3), nullable=False),
        sa.Column("blocked_topics", postgresql.ARRAY(sa.Text()), nullable=False),
        sa.Column("created_at", TIMESTAMP, server_default=sa.func.now(), nullable=False),
        sa.CheckConstraint("kind IN ('standard', 'evaluator')", name="ck_teams_kind"),
        sa.CheckConstraint(
            "kind <> 'evaluator' OR expires_at IS NOT NULL", name="ck_teams_evaluator_expires"
        ),
        sa.CheckConstraint(
            "rpm >= 0 AND monthly_budget_inr >= 0 AND monthly_token_cap >= 0",
            name="ck_teams_limits",
        ),
    )
    op.create_index("ix_teams_kind_created_at", "teams", ["kind", "created_at"])
    op.create_table(
        "api_keys",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("team_id", sa.Uuid(), sa.ForeignKey("teams.id"), nullable=False),
        sa.Column("prefix", sa.String(16), nullable=False),
        sa.Column("key_hash", sa.LargeBinary(), nullable=False, unique=True),
        sa.Column("created_at", TIMESTAMP, server_default=sa.func.now(), nullable=False),
        sa.Column("revoked_at", TIMESTAMP),
    )
    op.create_index("ix_api_keys_team_id", "api_keys", ["team_id"])
    op.create_table(
        "audit_log",
        sa.Column("id", sa.BigInteger(), sa.Identity(always=True), primary_key=True),
        sa.Column("at", TIMESTAMP, server_default=sa.func.now(), nullable=False),
        sa.Column("actor", sa.String(64), nullable=False),
        sa.Column("action", sa.String(64), nullable=False),
        sa.Column("team_id", sa.Uuid()),
        sa.Column("detail", postgresql.JSONB(), nullable=False),
    )
    op.create_index("ix_audit_log_team_id_id", "audit_log", ["team_id", "id"])

    # Sent on commit, so a gateway never hears about a change it cannot read yet.
    op.execute("""
        CREATE FUNCTION tomato_notify_config() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            PERFORM pg_notify('tomato_config', to_jsonb(COALESCE(NEW, OLD)) ->> TG_ARGV[0]);
            RETURN NULL;
        END $$
    """)
    for table, column in (("teams", "id"), ("api_keys", "team_id")):
        op.execute(
            f"CREATE TRIGGER {table}_notify_config AFTER UPDATE OR DELETE ON {table} "
            f"FOR EACH ROW EXECUTE FUNCTION tomato_notify_config('{column}')"
        )
    op.execute("""
        CREATE FUNCTION tomato_refuse_change() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            RAISE EXCEPTION '% is append-only', TG_TABLE_NAME;
        END $$
    """)
    op.execute(
        "CREATE TRIGGER audit_log_append_only BEFORE UPDATE OR DELETE ON audit_log "
        "FOR EACH ROW EXECUTE FUNCTION tomato_refuse_change()"
    )


def downgrade() -> None:
    op.drop_table("audit_log")
    op.drop_table("api_keys")
    op.drop_table("teams")
    op.execute("DROP FUNCTION tomato_refuse_change()")
    op.execute("DROP FUNCTION tomato_notify_config()")
