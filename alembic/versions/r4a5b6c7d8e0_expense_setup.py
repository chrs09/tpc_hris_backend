"""Expense setup: cost centers and expense categories (Finance)

Revision ID: r4a5b6c7d8e0
Revises: q3f4a5b6c7d9
Create Date: 2026-12-05
"""

from datetime import datetime

import sqlalchemy as sa
from alembic import op

revision = "r4a5b6c7d8e0"
down_revision = "q3f4a5b6c7d9"
branch_labels = None
depends_on = None

COST_CENTERS = [
    "Fleet Operations",
    "Fleet Maintenance",
    "Motorpool",
    "Consolacion Office",
    "Mandaue Office",
    "Admin",
]

# The categories Finance -> Expenses offered before this setup existed,
# so old expenses still match one. Finance sets their charge-to / cost
# center on the new page.
OLD_CATEGORIES = ["Supplies", "Auto parts", "Tires", "Legal", "Others"]


def upgrade():
    cost_centers = op.create_table(
        "tpc_expense_cost_centers",
        sa.Column("id", sa.Integer(), primary_key=True, index=True),
        sa.Column("name", sa.String(100), nullable=False, unique=True),
        sa.Column("description", sa.String(255), nullable=True),
        sa.Column("is_active", sa.Boolean(), nullable=False, server_default="1"),
        sa.Column("sort_order", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("created_at", sa.DateTime(), nullable=False),
    )
    categories = op.create_table(
        "tpc_expense_categories",
        sa.Column("id", sa.Integer(), primary_key=True, index=True),
        sa.Column("name", sa.String(100), nullable=False, unique=True),
        sa.Column("description", sa.String(255), nullable=True),
        sa.Column("charged_to", sa.String(20), nullable=False, server_default="cost_center"),
        sa.Column(
            "cost_center_id",
            sa.Integer(),
            sa.ForeignKey("tpc_expense_cost_centers.id"),
            nullable=True,
        ),
        sa.Column("access_roles", sa.JSON(), nullable=True),
        sa.Column("access_user_ids", sa.JSON(), nullable=True),
        sa.Column("requires_receipt", sa.Boolean(), nullable=False, server_default="1"),
        sa.Column("is_active", sa.Boolean(), nullable=False, server_default="1"),
        sa.Column("sort_order", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=True),
    )
    now = datetime.utcnow()
    op.bulk_insert(
        cost_centers,
        [
            {"name": name, "is_active": True, "sort_order": i, "created_at": now}
            for i, name in enumerate(COST_CENTERS)
        ],
    )
    op.bulk_insert(
        categories,
        [
            {
                "name": name,
                "charged_to": "cost_center",
                "requires_receipt": True,
                "is_active": True,
                "sort_order": i,
                "created_at": now,
            }
            for i, name in enumerate(OLD_CATEGORIES)
        ],
    )


def downgrade():
    op.drop_table("tpc_expense_categories")
    op.drop_table("tpc_expense_cost_centers")
