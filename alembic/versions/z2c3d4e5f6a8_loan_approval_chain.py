"""Loan Amortization follows the Org Chart: a new loan (or a change to
one) entered by anyone but a superadmin waits for the heads with "Loan
Amortization" ticked before payroll deducts it.

Revision ID: z2c3d4e5f6a8
Revises: y1b2c3d4e5f7
"""

import sqlalchemy as sa
from alembic import op

revision = "z2c3d4e5f6a8"
down_revision = "y1b2c3d4e5f7"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("tpc_employee_loans", sa.Column("approval_chain", sa.Text(), nullable=True))
    op.add_column("tpc_employee_loans", sa.Column("approval_step", sa.Integer(), nullable=True))
    op.add_column("tpc_employee_loans", sa.Column("approval_log", sa.Text(), nullable=True))
    op.add_column("tpc_employee_loans", sa.Column("approval_requested_by", sa.Integer(), nullable=True))
    op.add_column("tpc_employee_loans", sa.Column("pending_changes", sa.Text(), nullable=True))


def downgrade():
    op.drop_column("tpc_employee_loans", "pending_changes")
    op.drop_column("tpc_employee_loans", "approval_requested_by")
    op.drop_column("tpc_employee_loans", "approval_log")
    op.drop_column("tpc_employee_loans", "approval_step")
    op.drop_column("tpc_employee_loans", "approval_chain")
