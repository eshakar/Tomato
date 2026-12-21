"""Prompt registry, eval datasets and eval runs

Revision ID: 0006
Revises: 0005
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import ARRAY, JSONB

revision = "0006"
down_revision = "0005"
branch_labels = None
depends_on = None

TIMESTAMP = sa.DateTime(timezone=True)
APPEND_ONLY = ("prompt_versions", "prompt_releases", "eval_datasets", "eval_cases")


def _created_at() -> "sa.Column[object]":
    return sa.Column("created_at", TIMESTAMP, nullable=False, server_default=sa.func.now())


def _team_kinds(kinds: str) -> None:
    op.drop_constraint("ck_teams_kind", "teams", type_="check")
    op.create_check_constraint("ck_teams_kind", "teams", f"kind IN ({kinds})")


def upgrade() -> None:
    _team_kinds("'standard', 'evaluator', 'eval_run'")
    op.add_column("teams", sa.Column("owner_team_id", sa.Uuid()))
    op.create_foreign_key("teams_owner_team_id_fkey", "teams", "teams", ["owner_team_id"], ["id"])

    op.create_table(
        "prompts",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("team_id", sa.Uuid(), sa.ForeignKey("teams.id"), nullable=False),
        sa.Column("name", sa.String(63), nullable=False),
        sa.Column("description", sa.Text(), nullable=False),
        sa.Column("active_version", sa.Integer()),
        _created_at(),
        sa.UniqueConstraint("team_id", "name", name="uq_prompts_team_id_name"),
    )
    op.create_table(
        "prompt_versions",
        sa.Column("prompt_id", sa.Uuid(), sa.ForeignKey("prompts.id"), primary_key=True),
        sa.Column("number", sa.Integer(), primary_key=True, autoincrement=False),
        sa.Column("messages", JSONB(), nullable=False),
        sa.Column("variables", JSONB(), nullable=False),
        sa.Column("note", sa.Text(), nullable=False),
        _created_at(),
    )
    # So that a prompt can only ever point at a version it really has.
    op.create_foreign_key(
        "fk_prompts_active_version",
        "prompts",
        "prompt_versions",
        ["id", "active_version"],
        ["prompt_id", "number"],
    )
    op.create_table(
        "prompt_releases",
        sa.Column("id", sa.BigInteger(), sa.Identity(always=True), primary_key=True),
        sa.Column("prompt_id", sa.Uuid(), sa.ForeignKey("prompts.id"), nullable=False),
        sa.Column("at", TIMESTAMP, nullable=False, server_default=sa.func.now()),
        sa.Column("actor", sa.String(64), nullable=False),
        sa.Column("action", sa.String(16), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("previous", sa.Integer()),
    )
    op.create_index("ix_prompt_releases_prompt_id_id", "prompt_releases", ["prompt_id", "id"])
    op.execute(
        "CREATE TRIGGER prompts_notify_config AFTER UPDATE OR DELETE ON prompts "
        "FOR EACH ROW EXECUTE FUNCTION tomato_notify_config('team_id')"
    )

    op.create_table(
        "eval_datasets",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("team_id", sa.Uuid(), sa.ForeignKey("teams.id"), nullable=False),
        sa.Column("name", sa.String(63), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("labels", ARRAY(sa.Text()), nullable=False),
        sa.Column("note", sa.Text(), nullable=False),
        _created_at(),
        sa.UniqueConstraint(
            "team_id", "name", "version", name="uq_eval_datasets_team_name_version"
        ),
    )
    op.create_table(
        "eval_cases",
        sa.Column("dataset_id", sa.Uuid(), sa.ForeignKey("eval_datasets.id"), primary_key=True),
        sa.Column("case_id", sa.String(64), primary_key=True),
        sa.Column("variables", JSONB(), nullable=False),
        sa.Column("expected", sa.String(64), nullable=False),
    )
    op.create_table(
        "eval_runs",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("team_id", sa.Uuid(), sa.ForeignKey("teams.id"), nullable=False),
        sa.Column("prompt_id", sa.Uuid(), sa.ForeignKey("prompts.id"), nullable=False),
        sa.Column("dataset_id", sa.Uuid(), sa.ForeignKey("eval_datasets.id"), nullable=False),
        sa.Column("prompt_versions", ARRAY(sa.Integer()), nullable=False),
        sa.Column("models", ARRAY(sa.Text()), nullable=False),
        sa.Column("max_output_tokens", sa.Integer(), nullable=False),
        sa.Column("provider_mode", sa.String(16), nullable=False),
        sa.Column("budget_inr", sa.Numeric(20, 8), nullable=False),
        sa.Column("estimate", JSONB(), nullable=False),
        sa.Column("idempotency_key", sa.String(100)),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("cancel_requested", sa.Boolean(), nullable=False),
        sa.Column("problem", sa.String(64)),
        _created_at(),
        sa.Column("started_at", TIMESTAMP),
        sa.Column("finished_at", TIMESTAMP),
        sa.Column("identity_team_id", sa.Uuid(), sa.ForeignKey("teams.id")),
        sa.Column("lease_owner", sa.String(64)),
        sa.Column("lease_until", TIMESTAMP),
        sa.Column("starts", sa.Integer(), nullable=False),
        sa.CheckConstraint(
            "status IN ('queued', 'running', 'finished', 'cancelled', 'failed')",
            name="ck_eval_runs_status",
        ),
        sa.UniqueConstraint("team_id", "idempotency_key", name="uq_eval_runs_team_idempotency_key"),
    )
    op.create_index("ix_eval_runs_team_id_created_at", "eval_runs", ["team_id", "created_at"])
    op.create_index(
        "ix_eval_runs_open",
        "eval_runs",
        ["created_at"],
        postgresql_where=sa.text("status IN ('queued', 'running')"),
    )
    op.create_table(
        "eval_results",
        sa.Column("run_id", sa.Uuid(), sa.ForeignKey("eval_runs.id"), primary_key=True),
        sa.Column("prompt_version", sa.Integer(), primary_key=True, autoincrement=False),
        sa.Column("model", sa.String(200), primary_key=True),
        sa.Column("case_id", sa.String(64), primary_key=True),
        sa.Column("expected", sa.String(64), nullable=False),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("actual", sa.String(64)),
        sa.Column("correct", sa.Boolean(), nullable=False),
        sa.Column("reply", sa.Text()),
        sa.Column("error_code", sa.String(64)),
        sa.Column("tries", sa.Integer(), nullable=False),
        sa.Column("request_ids", ARRAY(sa.Text()), nullable=False),
        sa.Column("latency_ms", sa.Integer()),
        sa.Column("input_tokens", sa.BigInteger()),
        sa.Column("output_tokens", sa.BigInteger()),
        sa.Column("finished_at", TIMESTAMP),
        sa.CheckConstraint(
            "status IN ('pending', 'answered', 'failed', 'skipped')", name="ck_eval_results_status"
        ),
    )
    for table in APPEND_ONLY:
        op.execute(
            f"CREATE TRIGGER {table}_append_only BEFORE UPDATE OR DELETE ON {table} "
            "FOR EACH ROW EXECUTE FUNCTION tomato_refuse_change()"
        )


def downgrade() -> None:
    op.drop_table("eval_results")
    op.drop_table("eval_runs")
    op.drop_table("eval_cases")
    op.drop_table("eval_datasets")
    op.drop_table("prompt_releases")
    op.drop_constraint("fk_prompts_active_version", "prompts", type_="foreignkey")
    op.drop_table("prompt_versions")
    op.drop_table("prompts")
    op.drop_constraint("teams_owner_team_id_fkey", "teams", type_="foreignkey")
    op.drop_column("teams", "owner_team_id")
    # The ledger keeps their spending. The older constraint has no word for these teams.
    op.execute("UPDATE teams SET kind = 'standard', active = false WHERE kind = 'eval_run'")
    _team_kinds("'standard', 'evaluator'")
