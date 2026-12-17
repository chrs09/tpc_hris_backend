"""Trip charges: a "noted / for charging" step between preparing and
approving (who noted it, when).

Revision ID: e7b8c9d0e1f3
Revises: d6a7b8c9d0e2
"""

import sqlalchemy as sa
from alembic import op

revision = "e7b8c9d0e1f3"
down_revision = "d6a7b8c9d0e2"
branch_labels = None
depends_on = None


FK = "fk_tpc_trip_charges_noted_by_user_id"


def upgrade():
    op.add_column("tpc_trip_charges", sa.Column("noted_by_user_id", sa.Integer(), nullable=True))
    op.add_column("tpc_trip_charges", sa.Column("noted_at", sa.DateTime(), nullable=True))
    op.create_foreign_key(FK, "tpc_trip_charges", "tpc_users", ["noted_by_user_id"], ["id"])


def downgrade():
    op.drop_constraint(FK, "tpc_trip_charges", type_="foreignkey")
    op.drop_column("tpc_trip_charges", "noted_at")
    op.drop_column("tpc_trip_charges", "noted_by_user_id")
