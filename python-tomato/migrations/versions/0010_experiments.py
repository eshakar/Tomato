"""A/B experiments on prompt versions, with caller feedback

Revision ID: 0010
Revises: 0009

New tables and new nullable or defaulted trace columns only, so a gateway or trace worker of the
previous release keeps working on this schema: it writes traces without the new columns and never
reads the new tables.
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "0010"
down_revision = "0009"
branch_labels = None
depends_on = None

TIMESTAMP = sa.DateTime(timezone=True)


def upgrade() -> None:
    op.create_table(
        "experiments",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("team_id", sa.Uuid(), sa.ForeignKey("teams.id"), nullable=False),
        sa.Column("prompt_id", sa.Uuid(), sa.ForeignKey("prompts.id"), nullable=False),
        sa.Column("name", sa.String(63), nullable=False),
        sa.Column("note", sa.Text(), nullable=False),
        sa.Column("salt", sa.LargeBinary(16), nullable=False),
        sa.Column("variants", JSONB(), nullable=False),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("started_at", TIMESTAMP, nullable=False, server_default=sa.func.now()),
        sa.Column("started_by", sa.String(64), nullable=False),
        sa.Column("ended_at", TIMESTAMP),
        sa.Column("ended_by", sa.String(64)),
        sa.Column("end_note", sa.Text()),
        sa.CheckConstraint("status IN ('running', 'rolled_back')", name="ck_experiments_status"),
        sa.UniqueConstraint("prompt_id", "name", name="uq_experiments_prompt_id_name"),
    )
    # One running experiment per prompt, however many requests to start one arrive together.
    op.create_index(
        "uq_experiments_running",
        "experiments",
        ["prompt_id"],
        unique=True,
        postgresql_where=sa.text("status = 'running'"),
    )
    # Starting, and rolling back, changes what a team's requests get: tell every gateway.
    op.execute(
        "CREATE TRIGGER experiments_notify_config AFTER INSERT OR UPDATE OR DELETE ON experiments "
        "FOR EACH ROW EXECUTE FUNCTION tomato_notify_config('team_id')"
    )

    op.add_column("request_traces", sa.Column("experiment_id", sa.Uuid()))
    op.add_column("request_traces", sa.Column("variant", sa.String(32)))
    op.add_column("request_traces", sa.Column("experiment_unit", sa.String(16)))
    op.add_column("request_traces", sa.Column("finish_reason", sa.String(32)))
    op.add_column(
        "request_traces",
        sa.Column("model_refusal", sa.Boolean(), nullable=False, server_default=sa.false()),
    )
    op.create_index(
        "ix_request_traces_experiment_id",
        "request_traces",
        ["experiment_id", "variant"],
        postgresql_where=sa.text("experiment_id IS NOT NULL"),
    )

    # One answer per request: a newer report replaces the older one.
    op.create_table(
        "request_feedback",
        sa.Column("request_id", sa.String(64), primary_key=True),
        sa.Column("team_id", sa.Uuid(), nullable=False),
        sa.Column("experiment_id", sa.Uuid(), nullable=False),
        sa.Column("variant", sa.String(32), nullable=False),
        sa.Column("outcome", sa.String(16), nullable=False),
        sa.Column("score", sa.Float()),
        sa.Column("created_at", TIMESTAMP, nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", TIMESTAMP, nullable=False, server_default=sa.func.now()),
        sa.CheckConstraint("outcome IN ('success', 'failure')", name="ck_request_feedback_outcome"),
        sa.CheckConstraint(
            "score IS NULL OR (score >= 0 AND score <= 1)", name="ck_request_feedback_score"
        ),
    )
    op.create_index(
        "ix_request_feedback_experiment_id", "request_feedback", ["experiment_id", "variant"]
    )


def downgrade() -> None:
    op.drop_table("request_feedback")
    op.drop_index("ix_request_traces_experiment_id", "request_traces")
    for column in ("model_refusal", "finish_reason", "experiment_unit", "variant", "experiment_id"):
        op.drop_column("request_traces", column)
    op.drop_table("experiments")
