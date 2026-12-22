"""loan history log

Revision ID: h6f7a8b9c0d2
Revises: g5e6f7a8b9c1
"""

import sqlalchemy as sa
from alembic import op

revision = "h6f7a8b9c0d2"
down_revision = "g5e6f7a8b9c1"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "tpc_employee_loan_logs",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("loan_id", sa.Integer(), nullable=False),
        sa.Column("action", sa.String(40), nullable=False),
        sa.Column("changes", sa.Text(), nullable=True),
        sa.Column("note", sa.String(300), nullable=True),
        sa.Column("user_id", sa.Integer(), nullable=True),
        sa.Column("created_at", sa.DateTime(), server_default=sa.func.now()),
    )
    op.create_index("ix_tpc_employee_loan_logs_loan_id", "tpc_employee_loan_logs", ["loan_id"])
    # Loans entered before the history was kept: one "Added" line each.
    op.execute(
        "INSERT INTO tpc_employee_loan_logs (loan_id, action, note, user_id, created_at) "
        "SELECT id, 'added', 'Entered before the loan history was kept.', created_by, created_at "
        "FROM tpc_employee_loans"
    )


def downgrade():
    op.drop_index("ix_tpc_employee_loan_logs_loan_id", table_name="tpc_employee_loan_logs")
    op.drop_table("tpc_employee_loan_logs")
