"""Fuel: Finance's corrections of the receipt figures, originals kept.

Revision ID: o3a4b5c6d7e9
Revises: n2f3a4b5c6d8
"""

import sqlalchemy as sa
from alembic import op

revision = "o3a4b5c6d7e9"
down_revision = "n2f3a4b5c6d8"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "tpc_fuel_corrections",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("fuel_request_id", sa.Integer(), sa.ForeignKey("tpc_fuel_requests.id"), nullable=False, index=True),
        sa.Column("kind", sa.String(12), nullable=False),
        sa.Column("status", sa.String(12), nullable=False, index=True),
        sa.Column("original_liters", sa.Numeric(10, 2), nullable=True),
        sa.Column("corrected_liters", sa.Numeric(10, 2), nullable=False),
        sa.Column("original_amount", sa.Numeric(12, 2), nullable=True),
        sa.Column("corrected_amount", sa.Numeric(12, 2), nullable=False),
        sa.Column("reason", sa.Text(), nullable=False),
        sa.Column("receipt_photo_url", sa.String(500), nullable=True),
        sa.Column("corrected_by_user_id", sa.Integer(), sa.ForeignKey("tpc_users.id"), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("decided_by_user_id", sa.Integer(), sa.ForeignKey("tpc_users.id"), nullable=True),
        sa.Column("decided_at", sa.DateTime(), nullable=True),
        sa.Column("decision_note", sa.Text(), nullable=True),
    )


def downgrade():
    op.drop_table("tpc_fuel_corrections")
