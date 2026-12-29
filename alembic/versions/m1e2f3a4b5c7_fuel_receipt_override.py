"""Fuel requests: superadmin receipt override (who, when, why)

Revision ID: m1e2f3a4b5c7
Revises: l0d1e2f3a4b6
"""

import sqlalchemy as sa
from alembic import op

revision = "m1e2f3a4b5c7"
down_revision = "l0d1e2f3a4b6"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("tpc_fuel_requests", sa.Column("receipt_override_by_user_id", sa.Integer(), nullable=True))
    op.add_column("tpc_fuel_requests", sa.Column("receipt_override_at", sa.DateTime(), nullable=True))
    op.add_column("tpc_fuel_requests", sa.Column("receipt_override_reason", sa.Text(), nullable=True))
    op.create_foreign_key(
        "fk_fuel_requests_override_user",
        "tpc_fuel_requests",
        "tpc_users",
        ["receipt_override_by_user_id"],
        ["id"],
    )


def downgrade():
    op.drop_constraint("fk_fuel_requests_override_user", "tpc_fuel_requests", type_="foreignkey")
    op.drop_column("tpc_fuel_requests", "receipt_override_reason")
    op.drop_column("tpc_fuel_requests", "receipt_override_at")
    op.drop_column("tpc_fuel_requests", "receipt_override_by_user_id")
