"""Trip Dashboard access limited to chosen hubs (tpc_employee_module_access.
hub_ids) and the Org Chart approval chain on trip corrections (helper
change on a trip on the road).

Revision ID: x0a1b2c3d4e6
Revises: w9f0a1b2c3d5
"""

import sqlalchemy as sa
from alembic import op

revision = "x0a1b2c3d4e6"
down_revision = "w9f0a1b2c3d5"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("tpc_employee_module_access", sa.Column("hub_ids", sa.Text(), nullable=True))
    op.add_column("tpc_trip_corrections", sa.Column("approval_chain", sa.Text(), nullable=True))
    op.add_column(
        "tpc_trip_corrections",
        sa.Column("approval_step", sa.Integer(), nullable=False, server_default="0"),
    )
    op.add_column("tpc_trip_corrections", sa.Column("approval_log", sa.Text(), nullable=True))


def downgrade():
    op.drop_column("tpc_trip_corrections", "approval_log")
    op.drop_column("tpc_trip_corrections", "approval_step")
    op.drop_column("tpc_trip_corrections", "approval_chain")
    op.drop_column("tpc_employee_module_access", "hub_ids")
