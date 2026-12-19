"""HR approvals: new hire requests (applicant -> employee) and approval
columns on Work History changes

Revision ID: c1f2a3b4c5d7
Revises: b0e1f2a3b4c6
"""

import sqlalchemy as sa
from alembic import op

revision = "c1f2a3b4c5d7"
down_revision = "b0e1f2a3b4c6"
branch_labels = None
depends_on = None

JOB = "tpc_employee_job_changes"
FK_APPROVED = "fk_tpc_employee_job_changes_approved_by_user_id"


def upgrade():
    op.add_column(JOB, sa.Column("requested", sa.Text(), nullable=True))
    op.add_column(JOB, sa.Column("approved_by_user_id", sa.Integer(), nullable=True))
    op.add_column(JOB, sa.Column("approved_at", sa.DateTime(), nullable=True))
    op.add_column(JOB, sa.Column("decision_note", sa.Text(), nullable=True))
    op.create_foreign_key(FK_APPROVED, JOB, "tpc_users", ["approved_by_user_id"], ["id"])

    op.create_table(
        "tpc_new_hire_requests",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column(
            "applicant_id",
            sa.Integer(),
            sa.ForeignKey("tpc_applicants.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("status", sa.String(20), nullable=False, server_default="PENDING"),
        sa.Column("department", sa.String(100), nullable=False),
        sa.Column("position", sa.String(150), nullable=True),
        sa.Column("start_date", sa.Date(), nullable=False),
        sa.Column("employment_type", sa.String(20), nullable=True),
        sa.Column("payroll_type", sa.String(20), nullable=True),
        sa.Column(
            "schedule_template_id",
            sa.Integer(),
            sa.ForeignKey("tpc_schedule_templates.id"),
            nullable=True,
        ),
        sa.Column("daily_rate", sa.Numeric(10, 2), nullable=True),
        sa.Column("monthly_basic", sa.Numeric(10, 2), nullable=True),
        sa.Column("monthly_allow", sa.Numeric(10, 2), nullable=True),
        sa.Column("note", sa.Text(), nullable=True),
        sa.Column("requested_by_user_id", sa.Integer(), sa.ForeignKey("tpc_users.id"), nullable=True),
        sa.Column("requested_at", sa.DateTime(), nullable=False),
        sa.Column("decided_by_user_id", sa.Integer(), sa.ForeignKey("tpc_users.id"), nullable=True),
        sa.Column("decided_at", sa.DateTime(), nullable=True),
        sa.Column("decision_note", sa.Text(), nullable=True),
        sa.Column("employee_id", sa.Integer(), sa.ForeignKey("tpc_employees.id"), nullable=True),
    )
    op.create_index("ix_tpc_new_hire_requests_applicant_id", "tpc_new_hire_requests", ["applicant_id"])
    op.create_index("ix_tpc_new_hire_requests_status", "tpc_new_hire_requests", ["status"])


def downgrade():
    op.drop_index("ix_tpc_new_hire_requests_status", table_name="tpc_new_hire_requests")
    op.drop_index("ix_tpc_new_hire_requests_applicant_id", table_name="tpc_new_hire_requests")
    op.drop_table("tpc_new_hire_requests")
    op.drop_constraint(FK_APPROVED, JOB, type_="foreignkey")
    op.drop_column(JOB, "decision_note")
    op.drop_column(JOB, "approved_at")
    op.drop_column(JOB, "approved_by_user_id")
    op.drop_column(JOB, "requested")
