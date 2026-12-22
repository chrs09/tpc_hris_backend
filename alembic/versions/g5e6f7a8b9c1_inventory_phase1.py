"""Inventory phase 1: items, locations, receivings, stock docs, ledger, empties

Revision ID: g5e6f7a8b9c1
Revises: f4d5e6f7a8b0
"""

import sqlalchemy as sa
from alembic import op

revision = "g5e6f7a8b9c1"
down_revision = "f4d5e6f7a8b0"
branch_labels = None
depends_on = None


def _id():
    return sa.Column("id", sa.Integer(), primary_key=True)


def _user(name):
    return sa.Column(name, sa.Integer(), sa.ForeignKey("tpc_users.id"), nullable=True)


def upgrade():
    op.create_table(
        "tpc_inv_items",
        _id(),
        sa.Column("code", sa.String(50), nullable=True, unique=True),
        sa.Column("name", sa.String(200), nullable=False),
        sa.Column("category", sa.String(80), nullable=True),
        sa.Column("supplier_id", sa.Integer(), sa.ForeignKey("tpc_suppliers.id"), nullable=True),
        sa.Column("supplier_article_no", sa.String(50), nullable=True),
        sa.Column("pack_size", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("case_label", sa.String(20), nullable=False, server_default="case"),
        sa.Column("piece_label", sa.String(20), nullable=False, server_default="pc"),
        sa.Column("is_container", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("deposit_amount", sa.Numeric(12, 2), nullable=True),
        sa.Column("container_item_id", sa.Integer(), sa.ForeignKey("tpc_inv_items.id"), nullable=True),
        sa.Column("selling_price", sa.Numeric(12, 2), nullable=True),
        sa.Column("reorder_level", sa.Integer(), nullable=True),
        sa.Column("is_active", sa.Boolean(), nullable=False, server_default=sa.true()),
        _user("created_by_user_id"),
        sa.Column("created_at", sa.DateTime(), nullable=False),
    )
    op.create_index("ix_tpc_inv_items_name", "tpc_inv_items", ["name"])
    op.create_index("ix_tpc_inv_items_supplier_id", "tpc_inv_items", ["supplier_id"])
    op.create_index("ix_tpc_inv_items_supplier_article_no", "tpc_inv_items", ["supplier_article_no"])

    op.create_table(
        "tpc_inv_locations",
        _id(),
        sa.Column("name", sa.String(150), nullable=False, unique=True),
        sa.Column("kind", sa.String(20), nullable=False, server_default="warehouse"),
        sa.Column("vehicle_unit_id", sa.Integer(), sa.ForeignKey("tpc_vehicle_units.id"), nullable=True),
        sa.Column("address", sa.String(255), nullable=True),
        sa.Column("is_active", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column("created_at", sa.DateTime(), nullable=False),
    )

    op.create_table(
        "tpc_inv_receivings",
        _id(),
        sa.Column("status", sa.String(20), nullable=False, server_default="draft"),
        sa.Column("supplier_id", sa.Integer(), sa.ForeignKey("tpc_suppliers.id"), nullable=True),
        sa.Column("supplier_name", sa.String(200), nullable=True),
        sa.Column("dr_no", sa.String(60), nullable=True),
        sa.Column("order_no", sa.String(60), nullable=True),
        sa.Column("po_no", sa.String(60), nullable=True),
        sa.Column("load_no", sa.String(60), nullable=True),
        sa.Column("sales_route", sa.String(60), nullable=True),
        sa.Column("doc_date", sa.Date(), nullable=True),
        sa.Column("payment_terms", sa.String(120), nullable=True),
        sa.Column("location_id", sa.Integer(), sa.ForeignKey("tpc_inv_locations.id"), nullable=True),
        sa.Column("owner_company_id", sa.Integer(), sa.ForeignKey("tpc_companies.id"), nullable=True),
        sa.Column("purpose", sa.String(20), nullable=False, server_default="sale"),
        sa.Column("receipt_total", sa.Numeric(14, 2), nullable=True),
        sa.Column("photo_url", sa.String(1000), nullable=True),
        sa.Column("scan_text", sa.Text(), nullable=True),
        sa.Column("flagged", sa.Text(), nullable=True),
        sa.Column("notes", sa.Text(), nullable=True),
        _user("created_by_user_id"),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        _user("confirmed_by_user_id"),
        sa.Column("confirmed_at", sa.DateTime(), nullable=True),
        _user("voided_by_user_id"),
        sa.Column("voided_at", sa.DateTime(), nullable=True),
        sa.Column("void_reason", sa.Text(), nullable=True),
    )
    op.create_index("ix_tpc_inv_receivings_status", "tpc_inv_receivings", ["status"])
    op.create_index("ix_tpc_inv_receivings_dr_no", "tpc_inv_receivings", ["dr_no"])

    op.create_table(
        "tpc_inv_receiving_lines",
        _id(),
        sa.Column("receiving_id", sa.Integer(), sa.ForeignKey("tpc_inv_receivings.id", ondelete="CASCADE"), nullable=False),
        sa.Column("kind", sa.String(20), nullable=False, server_default="item"),
        sa.Column("item_id", sa.Integer(), sa.ForeignKey("tpc_inv_items.id"), nullable=True),
        sa.Column("article_no", sa.String(50), nullable=True),
        sa.Column("description", sa.String(255), nullable=True),
        sa.Column("qty", sa.Numeric(12, 2), nullable=False, server_default="0"),
        sa.Column("uom", sa.String(10), nullable=False, server_default="case"),
        sa.Column("unit_price", sa.Numeric(12, 2), nullable=True),
        sa.Column("discount", sa.Numeric(12, 2), nullable=True),
        sa.Column("amount", sa.Numeric(14, 2), nullable=True),
        sa.Column("note", sa.String(255), nullable=True),
        sa.Column("flagged", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("sort", sa.Integer(), nullable=False, server_default="0"),
    )
    op.create_index("ix_tpc_inv_receiving_lines_receiving_id", "tpc_inv_receiving_lines", ["receiving_id"])

    op.create_table(
        "tpc_inv_docs",
        _id(),
        sa.Column("kind", sa.String(20), nullable=False),
        sa.Column("status", sa.String(20), nullable=False, server_default="posted"),
        sa.Column("from_location_id", sa.Integer(), sa.ForeignKey("tpc_inv_locations.id"), nullable=False),
        sa.Column("to_location_id", sa.Integer(), sa.ForeignKey("tpc_inv_locations.id"), nullable=True),
        sa.Column("owner_company_id", sa.Integer(), sa.ForeignKey("tpc_companies.id"), nullable=True),
        sa.Column("purpose", sa.String(20), nullable=False, server_default="sale"),
        sa.Column("ref_no", sa.String(80), nullable=True),
        sa.Column("doc_date", sa.Date(), nullable=True),
        sa.Column("note", sa.Text(), nullable=True),
        _user("created_by_user_id"),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        _user("decided_by_user_id"),
        sa.Column("decided_at", sa.DateTime(), nullable=True),
        sa.Column("decision_note", sa.Text(), nullable=True),
    )
    op.create_index("ix_tpc_inv_docs_kind", "tpc_inv_docs", ["kind"])
    op.create_index("ix_tpc_inv_docs_status", "tpc_inv_docs", ["status"])

    op.create_table(
        "tpc_inv_doc_lines",
        _id(),
        sa.Column("doc_id", sa.Integer(), sa.ForeignKey("tpc_inv_docs.id", ondelete="CASCADE"), nullable=False),
        sa.Column("item_id", sa.Integer(), sa.ForeignKey("tpc_inv_items.id"), nullable=False),
        sa.Column("qty", sa.Integer(), nullable=False),
    )
    op.create_index("ix_tpc_inv_doc_lines_doc_id", "tpc_inv_doc_lines", ["doc_id"])

    op.create_table(
        "tpc_inv_movements",
        _id(),
        sa.Column("item_id", sa.Integer(), sa.ForeignKey("tpc_inv_items.id"), nullable=False),
        sa.Column("location_id", sa.Integer(), sa.ForeignKey("tpc_inv_locations.id"), nullable=False),
        sa.Column("owner_company_id", sa.Integer(), sa.ForeignKey("tpc_companies.id"), nullable=True),
        sa.Column("purpose", sa.String(20), nullable=False, server_default="sale"),
        sa.Column("qty", sa.Integer(), nullable=False),
        sa.Column("unit_cost", sa.Numeric(14, 4), nullable=True),
        sa.Column("kind", sa.String(20), nullable=False),
        sa.Column("source", sa.String(20), nullable=False),
        sa.Column("source_id", sa.Integer(), nullable=False),
        sa.Column("ref_no", sa.String(80), nullable=True),
        sa.Column("day", sa.Date(), nullable=False),
        _user("created_by_user_id"),
        sa.Column("created_at", sa.DateTime(), nullable=False),
    )
    for col in ("item_id", "location_id", "owner_company_id"):
        op.create_index(f"ix_tpc_inv_movements_{col}", "tpc_inv_movements", [col])

    op.create_table(
        "tpc_inv_empties",
        _id(),
        sa.Column("supplier_id", sa.Integer(), sa.ForeignKey("tpc_suppliers.id"), nullable=True),
        sa.Column("supplier_name", sa.String(200), nullable=True),
        sa.Column("item_id", sa.Integer(), sa.ForeignKey("tpc_inv_items.id"), nullable=False),
        sa.Column("qty", sa.Integer(), nullable=False),
        sa.Column("deposit_each", sa.Numeric(12, 2), nullable=True),
        sa.Column("source", sa.String(20), nullable=False),
        sa.Column("source_id", sa.Integer(), nullable=True),
        sa.Column("ref_no", sa.String(80), nullable=True),
        sa.Column("note", sa.String(255), nullable=True),
        sa.Column("day", sa.Date(), nullable=False),
        _user("created_by_user_id"),
        sa.Column("created_at", sa.DateTime(), nullable=False),
    )
    op.create_index("ix_tpc_inv_empties_supplier_id", "tpc_inv_empties", ["supplier_id"])
    op.create_index("ix_tpc_inv_empties_item_id", "tpc_inv_empties", ["item_id"])


def downgrade():
    for t in ("tpc_inv_empties", "tpc_inv_movements", "tpc_inv_doc_lines", "tpc_inv_docs",
              "tpc_inv_receiving_lines", "tpc_inv_receivings", "tpc_inv_locations", "tpc_inv_items"):
        op.drop_table(t)
