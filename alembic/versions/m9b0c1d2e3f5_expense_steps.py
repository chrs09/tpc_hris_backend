"""Finance expenses: Create -> Receive -> Pay steps

Revision ID: m9b0c1d2e3f5
Revises: l8a9b0c1d2e4
Create Date: 2026-12-01
"""

import sqlalchemy as sa
from alembic import op

revision = "m9b0c1d2e3f5"
down_revision = "l8a9b0c1d2e4"
branch_labels = None
depends_on = None

T = "tpc_finance_expenses"


def upgrade():
    op.add_column(
        T, sa.Column("step", sa.String(20), nullable=False, server_default="FOR_RECEIVING")
    )
    op.add_column(T, sa.Column("received_by_user_id", sa.Integer(), nullable=True))
    op.add_column(T, sa.Column("received_at", sa.DateTime(), nullable=True))
    op.add_column(T, sa.Column("returned_reason", sa.Text(), nullable=True))
    op.add_column(T, sa.Column("returned_by_user_id", sa.Integer(), nullable=True))
    op.add_column(T, sa.Column("returned_at", sa.DateTime(), nullable=True))
    op.add_column(T, sa.Column("paid_by_user_id", sa.Integer(), nullable=True))
    op.add_column(T, sa.Column("paid_at", sa.DateTime(), nullable=True))
    op.create_index("ix_tpc_finance_expenses_step", T, ["step"])
    # Made before the steps: already past receiving.
    op.execute(f"UPDATE {T} SET step = 'PAID' WHERE status = 'Paid'")
    op.execute(f"UPDATE {T} SET step = 'CANCELLED' WHERE status = 'Cancelled'")
    op.execute(
        f"UPDATE {T} SET step = 'FOR_PAYMENT' WHERE status NOT IN ('Paid', 'Cancelled') OR status IS NULL"
    )


def downgrade():
    op.drop_index("ix_tpc_finance_expenses_step", table_name=T)
    for col in (
        "paid_at",
        "paid_by_user_id",
        "returned_at",
        "returned_by_user_id",
        "returned_reason",
        "received_at",
        "received_by_user_id",
        "step",
    ):
        op.drop_column(T, col)
