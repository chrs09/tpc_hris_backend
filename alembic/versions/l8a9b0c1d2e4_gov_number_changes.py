"""Government number log: who encoded SSS / PhilHealth / Pag-IBIG / TIN

Revision ID: l8a9b0c1d2e4
Revises: k7f8a9b0c1d3
Create Date: 2026-11-30
"""

import sqlalchemy as sa
from alembic import op

revision = "l8a9b0c1d2e4"
down_revision = "k7f8a9b0c1d3"
branch_labels = None
depends_on = None

T = "tpc_gov_number_changes"


def upgrade():
    op.create_table(
        T,
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column(
            "employee_id",
            sa.Integer(),
            sa.ForeignKey("tpc_employees.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("field", sa.String(30), nullable=False),
        sa.Column("old_value", sa.String(50), nullable=True),
        sa.Column("new_value", sa.String(50), nullable=True),
        sa.Column("source", sa.String(40), nullable=True),
        sa.Column(
            "changed_by_user_id",
            sa.Integer(),
            sa.ForeignKey("tpc_users.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column("changed_by_name", sa.String(150), nullable=True),
        sa.Column("changed_at", sa.DateTime(), nullable=False),
    )
    op.create_index("ix_tpc_gov_number_changes_id", T, ["id"])
    op.create_index("ix_tpc_gov_number_changes_employee_id", T, ["employee_id"])
    op.create_index("ix_tpc_gov_number_changes_changed_at", T, ["changed_at"])


def downgrade():
    op.drop_index("ix_tpc_gov_number_changes_changed_at", table_name=T)
    op.drop_index("ix_tpc_gov_number_changes_employee_id", table_name=T)
    op.drop_index("ix_tpc_gov_number_changes_id", table_name=T)
    op.drop_table(T)
