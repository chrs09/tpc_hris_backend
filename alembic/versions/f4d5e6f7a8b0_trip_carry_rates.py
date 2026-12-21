"""Succeeding-trip rates after a carry-next-rate first trip (e.g. after KA)

Revision ID: f4d5e6f7a8b0
Revises: e3c4d5e6f7a9
"""

import sqlalchemy as sa
from alembic import op

revision = "f4d5e6f7a8b0"
down_revision = "e3c4d5e6f7a9"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "tpc_trip_carry_rates",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("first_profile_id", sa.Integer(), sa.ForeignKey("tpc_trip_rate_profiles.id"), nullable=False),
        sa.Column("next_profile_id", sa.Integer(), sa.ForeignKey("tpc_trip_rate_profiles.id"), nullable=False),
        sa.Column("effective_from", sa.Date(), nullable=False),
        sa.Column("driver_next_basic", sa.Numeric(10, 2), nullable=True),
        sa.Column("driver_next_other", sa.Numeric(10, 2), nullable=True),
        sa.Column("helper_next_basic", sa.Numeric(10, 2), nullable=True),
        sa.Column("helper_next_other", sa.Numeric(10, 2), nullable=True),
        sa.Column("notes", sa.Text(), nullable=True),
        sa.Column("created_by_user_id", sa.Integer(), sa.ForeignKey("tpc_users.id"), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
    )
    op.create_index("ix_tpc_trip_carry_rates_first_profile_id", "tpc_trip_carry_rates", ["first_profile_id"])
    op.create_index("ix_tpc_trip_carry_rates_next_profile_id", "tpc_trip_carry_rates", ["next_profile_id"])


def downgrade():
    op.drop_table("tpc_trip_carry_rates")
