"""Special trips: a per-trip driver / helper rate typed by the coordinator
(at dispatch or later), with a note, who set it and when.

Revision ID: f8c9d0e1f2a4
Revises: e7b8c9d0e1f3
"""

import sqlalchemy as sa
from alembic import op

revision = "f8c9d0e1f2a4"
down_revision = "e7b8c9d0e1f3"
branch_labels = None
depends_on = None


FK = "fk_tpc_trips_special_rate_by_user_id"


def upgrade():
    op.add_column("tpc_trips", sa.Column("special_driver_rate", sa.Numeric(10, 2), nullable=True))
    op.add_column("tpc_trips", sa.Column("special_helper_rate", sa.Numeric(10, 2), nullable=True))
    op.add_column("tpc_trips", sa.Column("special_rate_note", sa.String(255), nullable=True))
    op.add_column("tpc_trips", sa.Column("special_rate_by_user_id", sa.Integer(), nullable=True))
    op.add_column("tpc_trips", sa.Column("special_rate_at", sa.DateTime(), nullable=True))
    op.create_foreign_key(FK, "tpc_trips", "tpc_users", ["special_rate_by_user_id"], ["id"])


def downgrade():
    op.drop_constraint(FK, "tpc_trips", type_="foreignkey")
    op.drop_column("tpc_trips", "special_rate_at")
    op.drop_column("tpc_trips", "special_rate_by_user_id")
    op.drop_column("tpc_trips", "special_rate_note")
    op.drop_column("tpc_trips", "special_helper_rate")
    op.drop_column("tpc_trips", "special_driver_rate")
