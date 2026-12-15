"""Blocked shipments: a superadmin blocks a shipment number from payroll;
every trip carrying it is left out of pay runs and incentives.

Revision ID: c5f6a7b8c9d1
Revises: b4e5f6a7b8c0
"""

import sqlalchemy as sa
from alembic import op

revision = "c5f6a7b8c9d1"
down_revision = "b4e5f6a7b8c0"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "tpc_blocked_shipments",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("shipment_no", sa.String(100), nullable=False),
        sa.Column("reason", sa.String(1000), nullable=False),
        sa.Column("blocked_by_user_id", sa.Integer(), sa.ForeignKey("tpc_users.id"), nullable=True),
        sa.Column("blocked_at", sa.DateTime(), nullable=False),
        sa.Column("unblocked_at", sa.DateTime(), nullable=True),
        sa.Column("unblocked_by_user_id", sa.Integer(), sa.ForeignKey("tpc_users.id"), nullable=True),
        sa.Column("unblock_reason", sa.String(1000), nullable=True),
    )
    op.create_index("ix_tpc_blocked_shipments_shipment_no", "tpc_blocked_shipments", ["shipment_no"])
    op.create_index("ix_tpc_blocked_shipments_unblocked_at", "tpc_blocked_shipments", ["unblocked_at"])


def downgrade():
    op.drop_index("ix_tpc_blocked_shipments_unblocked_at", table_name="tpc_blocked_shipments")
    op.drop_index("ix_tpc_blocked_shipments_shipment_no", table_name="tpc_blocked_shipments")
    op.drop_table("tpc_blocked_shipments")
