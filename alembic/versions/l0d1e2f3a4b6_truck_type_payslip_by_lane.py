"""Vehicle types: payslip_by_lane (own payslip rows by lane, e.g. 10WV)

Revision ID: l0d1e2f3a4b6
Revises: k9c0d1e2f3a5
"""

import sqlalchemy as sa
from alembic import op

revision = "l0d1e2f3a4b6"
down_revision = "k9c0d1e2f3a5"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column(
        "tpc_truck_types",
        sa.Column("payslip_by_lane", sa.Boolean(), nullable=False, server_default=sa.text("0")),
    )


def downgrade():
    op.drop_column("tpc_truck_types", "payslip_by_lane")
