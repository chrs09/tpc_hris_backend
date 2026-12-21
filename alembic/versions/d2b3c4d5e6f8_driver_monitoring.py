"""Driver Availability + Daily Driver Monitoring: day checks, holds, incidents

Revision ID: d2b3c4d5e6f8
Revises: c1f2a3b4c5d7
"""

import sqlalchemy as sa
from alembic import op

revision = "d2b3c4d5e6f8"
down_revision = "c1f2a3b4c5d7"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "tpc_driver_incidents",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("employee_id", sa.Integer(), sa.ForeignKey("tpc_employees.id"), nullable=False),
        sa.Column("incident_date", sa.Date(), nullable=False),
        sa.Column("plate_number", sa.String(50), nullable=True),
        sa.Column("vehicle_unit_id", sa.Integer(), sa.ForeignKey("tpc_vehicle_units.id"), nullable=True),
        sa.Column("trip_id", sa.Integer(), sa.ForeignKey("tpc_trips.id"), nullable=True),
        sa.Column("particulars", sa.Text(), nullable=False),
        sa.Column("estimated_damage", sa.Numeric(12, 2), nullable=True),
        sa.Column("actual_damage", sa.Numeric(12, 2), nullable=True),
        sa.Column("status", sa.String(20), nullable=False, server_default="open"),
        sa.Column("resolution_note", sa.Text(), nullable=True),
        sa.Column("trip_charge_id", sa.Integer(), sa.ForeignKey("tpc_trip_charges.id"), nullable=True),
        sa.Column("created_by_user_id", sa.Integer(), sa.ForeignKey("tpc_users.id"), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("resolved_by_user_id", sa.Integer(), sa.ForeignKey("tpc_users.id"), nullable=True),
        sa.Column("resolved_at", sa.DateTime(), nullable=True),
    )
    op.create_index("ix_tpc_driver_incidents_employee_id", "tpc_driver_incidents", ["employee_id"])
    op.create_index("ix_tpc_driver_incidents_status", "tpc_driver_incidents", ["status"])

    op.create_table(
        "tpc_driver_holds",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("employee_id", sa.Integer(), sa.ForeignKey("tpc_employees.id"), nullable=False),
        sa.Column("reason", sa.String(30), nullable=False),
        sa.Column("note", sa.Text(), nullable=True),
        sa.Column("started_by_user_id", sa.Integer(), sa.ForeignKey("tpc_users.id"), nullable=True),
        sa.Column("started_at", sa.DateTime(), nullable=False),
        sa.Column("released_by_user_id", sa.Integer(), sa.ForeignKey("tpc_users.id"), nullable=True),
        sa.Column("released_at", sa.DateTime(), nullable=True),
        sa.Column("release_note", sa.Text(), nullable=True),
        sa.Column("incident_id", sa.Integer(), sa.ForeignKey("tpc_driver_incidents.id"), nullable=True),
    )
    op.create_index("ix_tpc_driver_holds_employee_id", "tpc_driver_holds", ["employee_id"])
    op.create_index("ix_tpc_driver_holds_released_at", "tpc_driver_holds", ["released_at"])

    op.create_table(
        "tpc_driver_day_checks",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("employee_id", sa.Integer(), sa.ForeignKey("tpc_employees.id"), nullable=False),
        sa.Column("day", sa.Date(), nullable=False),
        sa.Column("action", sa.String(20), nullable=False),
        sa.Column("reason", sa.String(50), nullable=False),
        sa.Column("reason_note", sa.Text(), nullable=True),
        sa.Column("ops_by_user_id", sa.Integer(), sa.ForeignKey("tpc_users.id"), nullable=True),
        sa.Column("ops_at", sa.DateTime(), nullable=False),
        sa.Column("status", sa.String(20), nullable=False, server_default="for_hr"),
        sa.Column("hr_note", sa.Text(), nullable=True),
        sa.Column("hr_by_user_id", sa.Integer(), sa.ForeignKey("tpc_users.id"), nullable=True),
        sa.Column("hr_at", sa.DateTime(), nullable=True),
        sa.Column("hold_id", sa.Integer(), sa.ForeignKey("tpc_driver_holds.id"), nullable=True),
        sa.Column("incident_id", sa.Integer(), sa.ForeignKey("tpc_driver_incidents.id"), nullable=True),
        sa.UniqueConstraint("employee_id", "day", name="uq_driver_day_check"),
    )
    op.create_index("ix_tpc_driver_day_checks_employee_id", "tpc_driver_day_checks", ["employee_id"])
    op.create_index("ix_tpc_driver_day_checks_day", "tpc_driver_day_checks", ["day"])
    op.create_index("ix_tpc_driver_day_checks_status", "tpc_driver_day_checks", ["status"])


def downgrade():
    op.drop_table("tpc_driver_day_checks")
    op.drop_table("tpc_driver_holds")
    op.drop_table("tpc_driver_incidents")
