"""Stock issuance details: reorder level per stock item; per issue the cost
each (average cost when issued), reason, work order no., who received it
and where it posts (category, cost center).

Revision ID: t6c7d8e9f0a2
Revises: s5b6c7d8e9f1
"""

import sqlalchemy as sa
from alembic import op

revision = "t6c7d8e9f0a2"
down_revision = "s5b6c7d8e9f1"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("tpc_expense_particulars", sa.Column("reorder_level", sa.Numeric(12, 2), nullable=True))
    op.add_column("tpc_stock_issuances", sa.Column("unit_cost", sa.Numeric(14, 2), nullable=True))
    op.add_column("tpc_stock_issuances", sa.Column("reason", sa.String(40), nullable=True))
    op.add_column("tpc_stock_issuances", sa.Column("work_order_no", sa.String(50), nullable=True))
    op.add_column("tpc_stock_issuances", sa.Column("received_by_employee_id", sa.Integer(), nullable=True))
    op.add_column("tpc_stock_issuances", sa.Column("category_id", sa.Integer(), nullable=True))
    op.add_column("tpc_stock_issuances", sa.Column("cost_center_id", sa.Integer(), nullable=True))


def downgrade():
    for col in ("cost_center_id", "category_id", "received_by_employee_id", "work_order_no", "reason", "unit_cost"):
        op.drop_column("tpc_stock_issuances", col)
    op.drop_column("tpc_expense_particulars", "reorder_level")
