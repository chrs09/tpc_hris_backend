"""Adjustment runs on paid pay runs (late items paid right away) and
their lines.

Revision ID: b0e1f2a3b4c6
Revises: a9d0e1f2a3b5
"""

import sqlalchemy as sa
from alembic import op

revision = "b0e1f2a3b4c6"
down_revision = "a9d0e1f2a3b5"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "tpc_payroll_adjustment_runs",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column(
            "payroll_run_id",
            sa.Integer(),
            sa.ForeignKey("tpc_payroll_runs.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("department", sa.String(50), nullable=False),
        sa.Column("cutoff_period", sa.String(50), nullable=False),
        sa.Column("number", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("pay_date", sa.Date(), nullable=True),
        sa.Column("note", sa.String(255), nullable=True),
        sa.Column("status", sa.String(20), nullable=False, server_default="DRAFT"),
        sa.Column("total", sa.Numeric(14, 2), nullable=False, server_default="0"),
        sa.Column("created_by", sa.Integer(), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("submitted_by", sa.Integer(), nullable=True),
        sa.Column("submitted_at", sa.DateTime(), nullable=True),
        sa.Column("approved_by", sa.Integer(), nullable=True),
        sa.Column("approved_at", sa.DateTime(), nullable=True),
        sa.Column("paid_by", sa.Integer(), nullable=True),
        sa.Column("paid_at", sa.DateTime(), nullable=True),
        sa.Column("return_note", sa.String(500), nullable=True),
        sa.Column("log", sa.Text(), nullable=True),
    )
    op.create_index("ix_tpc_payroll_adjustment_runs_payroll_run_id", "tpc_payroll_adjustment_runs", ["payroll_run_id"])
    op.create_index("ix_tpc_payroll_adjustment_runs_department", "tpc_payroll_adjustment_runs", ["department"])
    op.create_index("ix_tpc_payroll_adjustment_runs_cutoff_period", "tpc_payroll_adjustment_runs", ["cutoff_period"])
    op.create_table(
        "tpc_payroll_adjustment_lines",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column(
            "run_id",
            sa.Integer(),
            sa.ForeignKey("tpc_payroll_adjustment_runs.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("employee_id", sa.Integer(), sa.ForeignKey("tpc_employees.id"), nullable=False),
        sa.Column("kind", sa.String(10), nullable=False, server_default="ADD"),
        sa.Column("description", sa.String(255), nullable=False),
        sa.Column("amount", sa.Numeric(12, 2), nullable=False),
        sa.Column("created_by", sa.Integer(), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
    )
    op.create_index("ix_tpc_payroll_adjustment_lines_run_id", "tpc_payroll_adjustment_lines", ["run_id"])
    op.create_index("ix_tpc_payroll_adjustment_lines_employee_id", "tpc_payroll_adjustment_lines", ["employee_id"])


def downgrade():
    op.drop_table("tpc_payroll_adjustment_lines")
    op.drop_table("tpc_payroll_adjustment_runs")
