# app/models/inventory.py
#
# Inventory (phase 1: stock in). One stock ledger -- tpc_inv_movements --
# where every line is an item, a location, an owner (a company in
# Administrator -> Companies; none = TPC's own stock), a purpose ("sale"
# or "storage" = kept for the owner, never sold) and a signed quantity in
# PIECES. Stock on hand is the sum. Documents that post to it:
#   InvReceiving  -- a supplier delivery receipt (scanned or typed),
#                    confirmed by a person; voiding posts the reverse
#   InvDoc        -- transfer / release to owner / return to supplier
#                    (post at once) and count adjustment (waits for a
#                    superadmin)
# Empties (containers on deposit) are their own running log per supplier.
# API: app/api/inventory.py. Sits beside Finance -> Stock Issuance.

from datetime import datetime

from sqlalchemy import Boolean, Column, Date, DateTime, ForeignKey, Integer, Numeric, String, Text
from sqlalchemy.orm import relationship

from app.core.database import Base

PURPOSES = ("sale", "storage")
LOCATION_KINDS = ("warehouse", "branch", "store", "truck")


class InvItem(Base):
    __tablename__ = "tpc_inv_items"

    id = Column(Integer, primary_key=True, index=True)
    code = Column(String(50), nullable=True, unique=True)
    name = Column(String(200), nullable=False, index=True)
    category = Column(String(80), nullable=True)
    supplier_id = Column(Integer, ForeignKey("tpc_suppliers.id"), nullable=True, index=True)
    # The supplier's own article / SKU number -- how scanned receipt lines
    # find the item.
    supplier_article_no = Column(String(50), nullable=True, index=True)
    # Pieces in one case (1 = sold / kept by the piece only).
    pack_size = Column(Integer, nullable=False, default=1)
    case_label = Column(String(20), nullable=False, default="case")
    piece_label = Column(String(20), nullable=False, default="pc")
    # A returnable container (bottle crate, shell) on deposit.
    is_container = Column(Boolean, nullable=False, default=False)
    deposit_amount = Column(Numeric(12, 2), nullable=True)
    # The empty that comes with this item (e.g. glass bottles -> crate).
    container_item_id = Column(Integer, ForeignKey("tpc_inv_items.id"), nullable=True)
    selling_price = Column(Numeric(12, 2), nullable=True)  # per piece
    reorder_level = Column(Integer, nullable=True)  # pieces
    is_active = Column(Boolean, nullable=False, default=True)
    created_by_user_id = Column(Integer, ForeignKey("tpc_users.id"), nullable=True)
    created_at = Column(DateTime, nullable=False, default=datetime.utcnow)

    supplier = relationship("Supplier")


class InvLocation(Base):
    __tablename__ = "tpc_inv_locations"

    id = Column(Integer, primary_key=True, index=True)
    name = Column(String(150), nullable=False, unique=True)
    kind = Column(String(20), nullable=False, default="warehouse")
    vehicle_unit_id = Column(Integer, ForeignKey("tpc_vehicle_units.id"), nullable=True)
    address = Column(String(255), nullable=True)
    is_active = Column(Boolean, nullable=False, default=True)
    created_at = Column(DateTime, nullable=False, default=datetime.utcnow)

    vehicle_unit = relationship("VehicleUnit")


class InvReceiving(Base):
    __tablename__ = "tpc_inv_receivings"

    id = Column(Integer, primary_key=True, index=True)
    # draft -> confirmed (stock posted) -> voided (reversed)
    status = Column(String(20), nullable=False, default="draft", index=True)
    supplier_id = Column(Integer, ForeignKey("tpc_suppliers.id"), nullable=True)
    supplier_name = Column(String(200), nullable=True)
    dr_no = Column(String(60), nullable=True, index=True)
    order_no = Column(String(60), nullable=True)
    po_no = Column(String(60), nullable=True)
    load_no = Column(String(60), nullable=True)
    sales_route = Column(String(60), nullable=True)
    doc_date = Column(Date, nullable=True)
    payment_terms = Column(String(120), nullable=True)
    location_id = Column(Integer, ForeignKey("tpc_inv_locations.id"), nullable=True)
    owner_company_id = Column(Integer, ForeignKey("tpc_companies.id"), nullable=True)
    purpose = Column(String(20), nullable=False, default="sale")
    # The total printed on the receipt; Confirm needs the lines to match.
    receipt_total = Column(Numeric(14, 2), nullable=True)
    photo_url = Column(String(1000), nullable=True)
    scan_text = Column(Text, nullable=True)
    # Field names the scan wasn't sure of (comma-joined), for the form.
    flagged = Column(Text, nullable=True)
    notes = Column(Text, nullable=True)
    created_by_user_id = Column(Integer, ForeignKey("tpc_users.id"), nullable=True)
    created_at = Column(DateTime, nullable=False, default=datetime.utcnow)
    confirmed_by_user_id = Column(Integer, ForeignKey("tpc_users.id"), nullable=True)
    confirmed_at = Column(DateTime, nullable=True)
    voided_by_user_id = Column(Integer, ForeignKey("tpc_users.id"), nullable=True)
    voided_at = Column(DateTime, nullable=True)
    void_reason = Column(Text, nullable=True)

    lines = relationship(
        "InvReceivingLine", cascade="all, delete-orphan", order_by="InvReceivingLine.sort",
        back_populates="receiving",
    )


class InvReceivingLine(Base):
    __tablename__ = "tpc_inv_receiving_lines"

    id = Column(Integer, primary_key=True, index=True)
    receiving_id = Column(Integer, ForeignKey("tpc_inv_receivings.id", ondelete="CASCADE"), nullable=False, index=True)
    # item: goods received; container: empties on deposit; return: goods
    # handed back at delivery (recorded only, not received).
    kind = Column(String(20), nullable=False, default="item")
    item_id = Column(Integer, ForeignKey("tpc_inv_items.id"), nullable=True)
    article_no = Column(String(50), nullable=True)
    description = Column(String(255), nullable=True)
    qty = Column(Numeric(12, 2), nullable=False, default=0)
    uom = Column(String(10), nullable=False, default="case")  # case / pc
    unit_price = Column(Numeric(12, 2), nullable=True)
    discount = Column(Numeric(12, 2), nullable=True)  # per unit, off the price
    amount = Column(Numeric(14, 2), nullable=True)
    note = Column(String(255), nullable=True)
    flagged = Column(Boolean, nullable=False, default=False)
    sort = Column(Integer, nullable=False, default=0)

    receiving = relationship("InvReceiving", back_populates="lines")
    item = relationship("InvItem")


class InvDoc(Base):
    """Transfer, release to owner, return to supplier, count adjustment."""

    __tablename__ = "tpc_inv_docs"

    id = Column(Integer, primary_key=True, index=True)
    kind = Column(String(20), nullable=False, index=True)  # transfer / release / return / adjust
    # posted / pending (adjust, waiting for a superadmin) / rejected / voided
    status = Column(String(20), nullable=False, default="posted", index=True)
    from_location_id = Column(Integer, ForeignKey("tpc_inv_locations.id"), nullable=False)
    to_location_id = Column(Integer, ForeignKey("tpc_inv_locations.id"), nullable=True)
    owner_company_id = Column(Integer, ForeignKey("tpc_companies.id"), nullable=True)
    purpose = Column(String(20), nullable=False, default="sale")
    ref_no = Column(String(80), nullable=True)
    doc_date = Column(Date, nullable=True)
    note = Column(Text, nullable=True)
    created_by_user_id = Column(Integer, ForeignKey("tpc_users.id"), nullable=True)
    created_at = Column(DateTime, nullable=False, default=datetime.utcnow)
    decided_by_user_id = Column(Integer, ForeignKey("tpc_users.id"), nullable=True)
    decided_at = Column(DateTime, nullable=True)
    decision_note = Column(Text, nullable=True)

    lines = relationship("InvDocLine", cascade="all, delete-orphan", back_populates="doc")


class InvDocLine(Base):
    __tablename__ = "tpc_inv_doc_lines"

    id = Column(Integer, primary_key=True, index=True)
    doc_id = Column(Integer, ForeignKey("tpc_inv_docs.id", ondelete="CASCADE"), nullable=False, index=True)
    item_id = Column(Integer, ForeignKey("tpc_inv_items.id"), nullable=False)
    qty = Column(Integer, nullable=False)  # pieces; an adjustment may be negative

    doc = relationship("InvDoc", back_populates="lines")
    item = relationship("InvItem")


class InvMovement(Base):
    """One signed line of the stock ledger (pieces)."""

    __tablename__ = "tpc_inv_movements"

    id = Column(Integer, primary_key=True, index=True)
    item_id = Column(Integer, ForeignKey("tpc_inv_items.id"), nullable=False, index=True)
    location_id = Column(Integer, ForeignKey("tpc_inv_locations.id"), nullable=False, index=True)
    owner_company_id = Column(Integer, ForeignKey("tpc_companies.id"), nullable=True, index=True)
    purpose = Column(String(20), nullable=False, default="sale")
    qty = Column(Integer, nullable=False)
    unit_cost = Column(Numeric(14, 4), nullable=True)  # per piece, on stock in
    # receive / receive_void / transfer_out / transfer_in / release /
    # return / adjust
    kind = Column(String(20), nullable=False)
    source = Column(String(20), nullable=False)  # receiving / doc
    source_id = Column(Integer, nullable=False)
    ref_no = Column(String(80), nullable=True)
    day = Column(Date, nullable=False)
    created_by_user_id = Column(Integer, ForeignKey("tpc_users.id"), nullable=True)
    created_at = Column(DateTime, nullable=False, default=datetime.utcnow)


class InvEmpty(Base):
    """Containers on deposit: + delivered by the supplier, - returned."""

    __tablename__ = "tpc_inv_empties"

    id = Column(Integer, primary_key=True, index=True)
    supplier_id = Column(Integer, ForeignKey("tpc_suppliers.id"), nullable=True, index=True)
    supplier_name = Column(String(200), nullable=True)
    item_id = Column(Integer, ForeignKey("tpc_inv_items.id"), nullable=False, index=True)
    qty = Column(Integer, nullable=False)
    deposit_each = Column(Numeric(12, 2), nullable=True)
    source = Column(String(20), nullable=False)  # receiving / return / void
    source_id = Column(Integer, nullable=True)
    ref_no = Column(String(80), nullable=True)
    note = Column(String(255), nullable=True)
    day = Column(Date, nullable=False)
    created_by_user_id = Column(Integer, ForeignKey("tpc_users.id"), nullable=True)
    created_at = Column(DateTime, nullable=False, default=datetime.utcnow)
