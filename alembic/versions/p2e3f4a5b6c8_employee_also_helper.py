"""Employees: also works as helper (e.g. a Motorpool mechanic)

Revision ID: p2e3f4a5b6c8
Revises: o1d2e3f4a5b7
Create Date: 2026-12-04
"""

import sqlalchemy as sa
from alembic import op

revision = "p2e3f4a5b6c8"
down_revision = "o1d2e3f4a5b7"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column(
        "tpc_employees",
        sa.Column("also_helper", sa.Boolean(), nullable=False, server_default="0"),
    )


def downgrade():
    op.drop_column("tpc_employees", "also_helper")
