"""trip charge shortage lines

Revision ID: j8b9c0d1e2f4
Revises: i7a8b9c0d1e3
"""

import sqlalchemy as sa
from alembic import op

revision = "j8b9c0d1e2f4"
down_revision = "i7a8b9c0d1e3"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("tpc_trip_charges", sa.Column("items", sa.Text(), nullable=True))


def downgrade():
    op.drop_column("tpc_trip_charges", "items")
