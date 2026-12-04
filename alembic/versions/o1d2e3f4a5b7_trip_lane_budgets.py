"""Lane budgets: preset trip budget per lane, a trip's snapshot, budget
check on trip expenses, fuel request -> trip

Revision ID: o1d2e3f4a5b7
Revises: n0c1d2e3f4a6
Create Date: 2026-12-04
"""

import sqlalchemy as sa
from alembic import op

revision = "o1d2e3f4a5b7"
down_revision = "n0c1d2e3f4a6"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "tpc_trip_lane_budgets",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("name", sa.String(150), nullable=True),
        sa.Column("truck_type_id", sa.Integer(), sa.ForeignKey("tpc_truck_types.id"), nullable=True),
        sa.Column("customer_tier_id", sa.Integer(), sa.ForeignKey("tpc_customer_tiers.id"), nullable=True),
        sa.Column("origin_store_id", sa.Integer(), sa.ForeignKey("tpc_stores.id"), nullable=True),
        sa.Column("destination_area", sa.String(100), nullable=True),
        sa.Column("destination_store_id", sa.Integer(), sa.ForeignKey("tpc_stores.id"), nullable=True),
        sa.Column("fuel_liters", sa.Numeric(10, 2), nullable=True),
        sa.Column("lines", sa.Text(), nullable=True),
        sa.Column("effective_from", sa.Date(), nullable=False),
        sa.Column("is_active", sa.Boolean(), nullable=False, server_default="1"),
        sa.Column("notes", sa.Text(), nullable=True),
        sa.Column("created_by", sa.Integer(), nullable=True),
        sa.Column("updated_by", sa.Integer(), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
    )
    for col in ("id", "truck_type_id", "customer_tier_id", "origin_store_id", "destination_area",
                "destination_store_id", "effective_from"):
        op.create_index(f"ix_tpc_trip_lane_budgets_{col}", "tpc_trip_lane_budgets", [col])

    op.create_table(
        "tpc_trip_budget_snapshots",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("trip_id", sa.Integer(), sa.ForeignKey("tpc_trips.id", ondelete="CASCADE"), nullable=False),
        sa.Column("lane_budget_id", sa.Integer(), sa.ForeignKey("tpc_trip_lane_budgets.id"), nullable=True),
        sa.Column("lane_label", sa.String(300), nullable=True),
        sa.Column("fuel_liters", sa.Numeric(10, 2), nullable=True),
        sa.Column("lines", sa.Text(), nullable=True),
        sa.Column("total", sa.Numeric(12, 2), nullable=False, server_default="0"),
        sa.Column("created_at", sa.DateTime(), nullable=False),
    )
    op.create_index("ix_tpc_trip_budget_snapshots_id", "tpc_trip_budget_snapshots", ["id"])
    op.create_index("ix_tpc_trip_budget_snapshots_trip_id", "tpc_trip_budget_snapshots", ["trip_id"], unique=True)

    # Trip Expenses: the lane budget at filing and how the request compared.
    op.add_column("tpc_trip_expenses", sa.Column("budget_total", sa.Numeric(12, 2), nullable=True))
    op.add_column("tpc_trip_expenses", sa.Column("budget_flag", sa.String(20), nullable=True))
    op.add_column("tpc_trip_expenses", sa.Column("budget_reason", sa.Text(), nullable=True))

    # Fuel request -> the trip it was for (lane's usual fuel).
    op.add_column("tpc_fuel_requests", sa.Column("trip_id", sa.Integer(), sa.ForeignKey("tpc_trips.id"), nullable=True))
    op.create_index("ix_tpc_fuel_requests_trip_id", "tpc_fuel_requests", ["trip_id"])


def downgrade():
    op.drop_index("ix_tpc_fuel_requests_trip_id", table_name="tpc_fuel_requests")
    op.drop_column("tpc_fuel_requests", "trip_id")
    op.drop_column("tpc_trip_expenses", "budget_reason")
    op.drop_column("tpc_trip_expenses", "budget_flag")
    op.drop_column("tpc_trip_expenses", "budget_total")
    op.drop_index("ix_tpc_trip_budget_snapshots_trip_id", table_name="tpc_trip_budget_snapshots")
    op.drop_index("ix_tpc_trip_budget_snapshots_id", table_name="tpc_trip_budget_snapshots")
    op.drop_table("tpc_trip_budget_snapshots")
    for col in ("id", "truck_type_id", "customer_tier_id", "origin_store_id", "destination_area",
                "destination_store_id", "effective_from"):
        op.drop_index(f"ix_tpc_trip_lane_budgets_{col}", table_name="tpc_trip_lane_budgets")
    op.drop_table("tpc_trip_lane_budgets")
