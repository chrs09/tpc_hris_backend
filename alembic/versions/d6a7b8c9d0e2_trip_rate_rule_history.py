"""Driver rate history: one row each time a driver rate is added,
changed or deleted.

Revision ID: d6a7b8c9d0e2
Revises: c5f6a7b8c9d1
"""

import sqlalchemy as sa
from alembic import op

revision = "d6a7b8c9d0e2"
down_revision = "c5f6a7b8c9d1"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "tpc_trip_rate_rule_history",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("rule_id", sa.Integer(), nullable=False),
        sa.Column("action", sa.String(10), nullable=False),
        sa.Column("trip_rate_profile_id", sa.Integer(), nullable=True),
        sa.Column("truck_type_id", sa.Integer(), nullable=True),
        sa.Column("origin_store_id", sa.Integer(), nullable=True),
        sa.Column("destination_area", sa.String(100), nullable=True),
        sa.Column("destination_store_id", sa.Integer(), nullable=True),
        sa.Column("label", sa.String(500), nullable=True),
        sa.Column("changes", sa.Text(), nullable=True),
        sa.Column("user_id", sa.Integer(), nullable=True),
        sa.Column("username", sa.String(50), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
    )
    op.create_index("ix_tpc_trip_rate_rule_history_rule_id", "tpc_trip_rate_rule_history", ["rule_id"])
    op.create_index(
        "ix_tpc_trip_rate_rule_history_trip_rate_profile_id",
        "tpc_trip_rate_rule_history",
        ["trip_rate_profile_id"],
    )
    op.create_index("ix_tpc_trip_rate_rule_history_created_at", "tpc_trip_rate_rule_history", ["created_at"])


def downgrade():
    op.drop_index("ix_tpc_trip_rate_rule_history_created_at", table_name="tpc_trip_rate_rule_history")
    op.drop_index("ix_tpc_trip_rate_rule_history_trip_rate_profile_id", table_name="tpc_trip_rate_rule_history")
    op.drop_index("ix_tpc_trip_rate_rule_history_rule_id", table_name="tpc_trip_rate_rule_history")
    op.drop_table("tpc_trip_rate_rule_history")
