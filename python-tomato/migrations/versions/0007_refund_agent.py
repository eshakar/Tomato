"""Mock orders and refunds, and the refund agent's conversations

Revision ID: 0007
Revises: 0006
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "0007"
down_revision = "0006"
branch_labels = None
depends_on = None

TIMESTAMP = sa.DateTime(timezone=True)
INR = sa.Numeric(12, 2)


def _created_at() -> "sa.Column[object]":
    return sa.Column("created_at", TIMESTAMP, nullable=False, server_default=sa.func.now())


def _customer() -> "sa.Column[object]":
    return sa.Column("customer_id", sa.Uuid(), sa.ForeignKey("refund_customers.id"), nullable=False)


def _conversation() -> "sa.Column[object]":
    return sa.Column(
        "conversation_id", sa.Uuid(), sa.ForeignKey("refund_conversations.id"), nullable=False
    )


def upgrade() -> None:
    op.create_table(
        "refund_customers",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("name", sa.String(100), nullable=False),
        sa.Column("token_hash", sa.LargeBinary(32), nullable=False, unique=True),
        sa.Column("expires_at", TIMESTAMP, nullable=False),
        _created_at(),
    )
    op.create_table(
        "refund_orders",
        sa.Column("id", sa.String(16), primary_key=True),
        _customer(),
        sa.Column("item", sa.String(200), nullable=False),
        sa.Column("price_inr", INR, nullable=False),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("delivered_on", sa.Date()),
        sa.Column("final_sale", sa.Boolean(), nullable=False),
        sa.Column("note", sa.Text(), nullable=False),
        _created_at(),
        sa.CheckConstraint("price_inr > 0", name="ck_refund_orders_price"),
        sa.CheckConstraint(
            "status IN ('processing', 'shipped', 'delivered', 'cancelled')",
            name="ck_refund_orders_status",
        ),
    )
    op.create_index("ix_refund_orders_customer_id", "refund_orders", ["customer_id"])
    op.create_table(
        "refund_conversations",
        sa.Column("id", sa.Uuid(), primary_key=True),
        _customer(),
        sa.Column("messages", JSONB(), nullable=False),
        sa.Column("checks", JSONB(), nullable=False),
        sa.Column("turns", sa.Integer(), nullable=False),
        sa.Column("steps", sa.Integer(), nullable=False),
        sa.Column("busy_token", sa.Uuid()),
        sa.Column("busy_until", TIMESTAMP),
        _created_at(),
    )
    op.create_index("ix_refund_conversations_customer_id", "refund_conversations", ["customer_id"])
    op.create_table(
        "refund_steps",
        sa.Column("id", sa.BigInteger(), sa.Identity(always=True), primary_key=True),
        _conversation(),
        sa.Column("at", TIMESTAMP, nullable=False),
        sa.Column("turn", sa.Integer(), nullable=False),
        sa.Column("step", sa.Integer(), nullable=False),
        sa.Column("kind", sa.String(16), nullable=False),
        sa.Column("name", sa.String(200), nullable=False),
        sa.Column("outcome", sa.String(64), nullable=False),
        sa.Column("order_id", sa.String(16)),
        sa.Column("request_id", sa.String(64)),
        sa.Column("prompt_version", sa.String(200)),
        sa.Column("duration_ms", sa.Integer(), nullable=False),
    )
    op.create_index("ix_refund_steps_conversation_id_id", "refund_steps", ["conversation_id", "id"])
    op.create_table(
        "refund_proposals",
        sa.Column("id", sa.Uuid(), primary_key=True),
        _conversation(),
        sa.Column("order_id", sa.String(16), sa.ForeignKey("refund_orders.id"), nullable=False),
        sa.Column("amount_inr", INR, nullable=False),
        sa.Column("reason", sa.String(16), nullable=False),
        sa.Column("used", sa.Boolean()),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("expires_at", TIMESTAMP, nullable=False),
        _created_at(),
        sa.CheckConstraint(
            "status IN ('open', 'confirmed', 'declined', 'replaced', 'refused')",
            name="ck_refund_proposals_status",
        ),
    )
    op.create_index(
        "uq_refund_proposals_open_order",
        "refund_proposals",
        ["order_id"],
        unique=True,
        postgresql_where=sa.text("status = 'open'"),
    )
    op.create_index("ix_refund_proposals_conversation_id", "refund_proposals", ["conversation_id"])
    op.create_table(
        "refunds",
        sa.Column("id", sa.Uuid(), primary_key=True),
        # Both are unique: one refund for an order, and one for a confirmation, whatever happens.
        sa.Column(
            "order_id",
            sa.String(16),
            sa.ForeignKey("refund_orders.id"),
            nullable=False,
            unique=True,
        ),
        sa.Column(
            "proposal_id",
            sa.Uuid(),
            sa.ForeignKey("refund_proposals.id"),
            nullable=False,
            unique=True,
        ),
        _customer(),
        sa.Column("amount_inr", INR, nullable=False),
        _created_at(),
    )
    op.create_index("ix_refunds_customer_id", "refunds", ["customer_id"])
    op.execute(
        "CREATE TRIGGER refunds_append_only BEFORE UPDATE OR DELETE ON refunds "
        "FOR EACH ROW EXECUTE FUNCTION tomato_refuse_change()"
    )
    op.create_table(
        "refund_escalations",
        sa.Column(
            "conversation_id",
            sa.Uuid(),
            sa.ForeignKey("refund_conversations.id"),
            primary_key=True,
        ),
        sa.Column("order_id", sa.String(16), sa.ForeignKey("refund_orders.id")),
        sa.Column("topic", sa.String(32), nullable=False),
        _created_at(),
    )


def downgrade() -> None:
    for table in (
        "refund_escalations",
        "refunds",
        "refund_proposals",
        "refund_steps",
        "refund_conversations",
        "refund_orders",
        "refund_customers",
    ):
        op.drop_table(table)
