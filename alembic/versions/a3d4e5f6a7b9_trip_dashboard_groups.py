"""Trip Dashboard access is limited by CDC / CPDC (the drivers' and
helpers' departments) instead of by hub: a Dashboard grant with "CDC"
ticked sees the trips of CdcDriver / CdcHelper people (hub_ids is no
longer used).

Revision ID: a3d4e5f6a7b9
Revises: z2c3d4e5f6a8
"""

import sqlalchemy as sa
from alembic import op

revision = "a3d4e5f6a7b9"
down_revision = "z2c3d4e5f6a8"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("tpc_employee_module_access", sa.Column("trip_groups", sa.Text(), nullable=True))


def downgrade():
    op.drop_column("tpc_employee_module_access", "trip_groups")
