"""Filing deadline per payroll group: time / trip corrections, trip
review and trip expenses for a cutoff close `filing_close_days` after the
cutoff ends (negative = before), approvers get `approval_extra_days`
more. NULL = no deadline (as before).

Revision ID: b4e5f6a7b8c0
Revises: a3d4e5f6a7b9
"""

import sqlalchemy as sa
from alembic import op

revision = "b4e5f6a7b8c0"
down_revision = "a3d4e5f6a7b9"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("tpc_payroll_cutoff_rules", sa.Column("filing_close_days", sa.Integer(), nullable=True))
    op.add_column("tpc_payroll_cutoff_rules", sa.Column("approval_extra_days", sa.Integer(), nullable=True))


def downgrade():
    op.drop_column("tpc_payroll_cutoff_rules", "approval_extra_days")
    op.drop_column("tpc_payroll_cutoff_rules", "filing_close_days")
