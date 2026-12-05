"""Expense lines: per-line category and charge, particulars setup, line
change log, stock issuance

Revision ID: s5b6c7d8e9f1
Revises: r4a5b6c7d8e0
Create Date: 2026-12-05
"""

import sqlalchemy as sa
from alembic import op

revision = "s5b6c7d8e9f1"
down_revision = "r4a5b6c7d8e0"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "tpc_expense_particulars",
        sa.Column("id", sa.Integer(), primary_key=True, index=True),
        sa.Column("name", sa.String(150), nullable=False, unique=True),
        sa.Column("default_unit", sa.String(50), nullable=True),
        sa.Column("category_id", sa.Integer(), sa.ForeignKey("tpc_expense_categories.id"), nullable=True),
        sa.Column("is_stock_item", sa.Boolean(), nullable=False, server_default="0"),
        sa.Column("is_active", sa.Boolean(), nullable=False, server_default="1"),
        sa.Column("from_expense", sa.Boolean(), nullable=False, server_default="0"),
        sa.Column("created_at", sa.DateTime(), nullable=False),
    )

    with op.batch_alter_table("tpc_finance_expense_items") as t:
        t.add_column(sa.Column("particular_id", sa.Integer(), nullable=True))
        t.add_column(sa.Column("category_id", sa.Integer(), nullable=True))
        t.add_column(sa.Column("charged_to", sa.String(20), nullable=True))
        t.add_column(sa.Column("cost_center_id", sa.Integer(), nullable=True))
        t.add_column(sa.Column("vehicle_id", sa.Integer(), nullable=True))
        t.add_column(sa.Column("trip_ref", sa.String(100), nullable=True))
        t.create_index("ix_tpc_finance_expense_items_particular_id", ["particular_id"])
        t.create_foreign_key("fk_expense_item_particular", "tpc_expense_particulars", ["particular_id"], ["id"])
        t.create_foreign_key("fk_expense_item_category", "tpc_expense_categories", ["category_id"], ["id"])
        t.create_foreign_key("fk_expense_item_cost_center", "tpc_expense_cost_centers", ["cost_center_id"], ["id"])
        t.create_foreign_key("fk_expense_item_vehicle", "tpc_vehicle_units", ["vehicle_id"], ["id"])

    op.create_table(
        "tpc_expense_item_changes",
        sa.Column("id", sa.Integer(), primary_key=True, index=True),
        sa.Column(
            "expense_id",
            sa.Integer(),
            sa.ForeignKey("tpc_finance_expenses.id", ondelete="CASCADE"),
            nullable=False,
            index=True,
        ),
        sa.Column("item_id", sa.Integer(), nullable=True),
        sa.Column("item_label", sa.String(255), nullable=True),
        sa.Column("field", sa.String(50), nullable=False),
        sa.Column("old_value", sa.String(255), nullable=True),
        sa.Column("new_value", sa.String(255), nullable=True),
        sa.Column("step", sa.String(20), nullable=True),
        sa.Column("changed_by_user_id", sa.Integer(), nullable=True),
        sa.Column("changed_at", sa.DateTime(), nullable=False),
    )

    op.create_table(
        "tpc_stock_issuances",
        sa.Column("id", sa.Integer(), primary_key=True, index=True),
        sa.Column(
            "particular_id",
            sa.Integer(),
            sa.ForeignKey("tpc_expense_particulars.id"),
            nullable=False,
            index=True,
        ),
        sa.Column("qty", sa.Numeric(12, 2), nullable=False),
        sa.Column("vehicle_id", sa.Integer(), sa.ForeignKey("tpc_vehicle_units.id"), nullable=True),
        sa.Column("issued_to", sa.String(150), nullable=True),
        sa.Column("issued_on", sa.Date(), nullable=False),
        sa.Column("notes", sa.String(255), nullable=True),
        sa.Column("issued_by_user_id", sa.Integer(), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("voided_at", sa.DateTime(), nullable=True),
        sa.Column("voided_by_user_id", sa.Integer(), nullable=True),
        sa.Column("void_reason", sa.String(255), nullable=True),
    )


def downgrade():
    op.drop_table("tpc_stock_issuances")
    op.drop_table("tpc_expense_item_changes")
    with op.batch_alter_table("tpc_finance_expense_items") as t:
        t.drop_constraint("fk_expense_item_vehicle", type_="foreignkey")
        t.drop_constraint("fk_expense_item_cost_center", type_="foreignkey")
        t.drop_constraint("fk_expense_item_category", type_="foreignkey")
        t.drop_constraint("fk_expense_item_particular", type_="foreignkey")
        t.drop_index("ix_tpc_finance_expense_items_particular_id")
        for col in ("trip_ref", "vehicle_id", "cost_center_id", "charged_to", "category_id", "particular_id"):
            t.drop_column(col)
    op.drop_table("tpc_expense_particulars")
