"""Store location changes: radius, trip, driver and GPS accuracy

Revision ID: k7f8a9b0c1d3
Revises: j6e7f8a9b0c2
Create Date: 2026-11-30
"""

import sqlalchemy as sa
from alembic import op

revision = "k7f8a9b0c1d3"
down_revision = "j6e7f8a9b0c2"
branch_labels = None
depends_on = None

T = "tpc_store_location_changes"


def upgrade():
    op.add_column(T, sa.Column("radius_m", sa.Integer(), nullable=True))
    op.add_column(T, sa.Column("trip_id", sa.Integer(), nullable=True))
    op.add_column(T, sa.Column("driver_name", sa.String(150), nullable=True))
    op.add_column(T, sa.Column("accuracy_m", sa.Float(), nullable=True))
    op.create_foreign_key(
        "fk_store_location_changes_trip", T, "tpc_trips", ["trip_id"], ["id"], ondelete="SET NULL"
    )


def downgrade():
    op.drop_constraint("fk_store_location_changes_trip", T, type_="foreignkey")
    op.drop_column(T, "accuracy_m")
    op.drop_column(T, "driver_name")
    op.drop_column(T, "trip_id")
    op.drop_column(T, "radius_m")
