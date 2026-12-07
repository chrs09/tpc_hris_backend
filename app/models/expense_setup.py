from datetime import datetime

from sqlalchemy import JSON, Boolean, Column, Date, DateTime, ForeignKey, Integer, Numeric, String
from sqlalchemy.orm import relationship

from app.core.database import Base


class ExpenseCostCenter(Base):
    """Where a cost lands when it isn't charged to a trip, truck or stock
    item (Fleet Operations, Motorpool, Mandaue Office, ...). Managed on
    Finance -> Cost Centers. Never deleted: a hidden one stays on the
    categories that already use it."""

    __tablename__ = "tpc_expense_cost_centers"

    id = Column(Integer, primary_key=True, index=True)
    name = Column(String(100), nullable=False, unique=True)
    description = Column(String(255), nullable=True)
    is_active = Column(Boolean, nullable=False, default=True, server_default="1")
    sort_order = Column(Integer, nullable=False, default=0, server_default="0")
    created_at = Column(DateTime, default=datetime.utcnow, nullable=False)


# What an expense in a category is charged to by default.
CHARGED_TO = ("trip", "truck", "stock_item", "cost_center")


class ExpenseCategory(Base):
    """An expense category set up on Finance -> Expense Categories: what
    it's charged to by default, its cost center (none for trip / truck),
    who may use it, and whether a receipt is required. The category's
    name is what Finance -> Expenses stores on each expense."""

    __tablename__ = "tpc_expense_categories"

    id = Column(Integer, primary_key=True, index=True)
    name = Column(String(100), nullable=False, unique=True)
    description = Column(String(255), nullable=True)
    charged_to = Column(String(20), nullable=False, default="cost_center", server_default="cost_center")
    cost_center_id = Column(Integer, ForeignKey("tpc_expense_cost_centers.id"), nullable=True)
    # Who may use it. Both empty = everyone who can encode expenses.
    access_roles = Column(JSON, nullable=True)
    access_user_ids = Column(JSON, nullable=True)
    requires_receipt = Column(Boolean, nullable=False, default=True, server_default="1")
    is_active = Column(Boolean, nullable=False, default=True, server_default="1")
    sort_order = Column(Integer, nullable=False, default=0, server_default="0")
    created_at = Column(DateTime, default=datetime.utcnow, nullable=False)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow, nullable=True)

    cost_center = relationship("ExpenseCostCenter")


class ExpenseParticular(Base):
    """A common item on expense lines (Finance -> Particulars): its usual
    unit and expense category. The expense form suggests these but still
    takes new text. A stock item (auto parts kept by the stock keeper)
    counts into stock when an expense line is charged to stock, and leaves
    it on Stock Issuance."""

    __tablename__ = "tpc_expense_particulars"

    id = Column(Integer, primary_key=True, index=True)
    name = Column(String(150), nullable=False, unique=True)
    default_unit = Column(String(50), nullable=True)
    category_id = Column(Integer, ForeignKey("tpc_expense_categories.id"), nullable=True)
    is_stock_item = Column(Boolean, nullable=False, default=False, server_default="0")
    is_active = Column(Boolean, nullable=False, default=True, server_default="1")
    # Added on its own when a new item was charged to stock on an expense.
    from_expense = Column(Boolean, nullable=False, default=False, server_default="0")
    # Stock items: at or below this many on hand = time to reorder.
    reorder_level = Column(Numeric(12, 2), nullable=True)
    created_at = Column(DateTime, default=datetime.utcnow, nullable=False)

    category = relationship("ExpenseCategory")


class ExpenseItemChange(Base):
    """One changed field on an expense line after it was saved (who, when,
    old -> new). Finance may correct a line's charge at any step; this is
    the trail."""

    __tablename__ = "tpc_expense_item_changes"

    id = Column(Integer, primary_key=True, index=True)
    expense_id = Column(Integer, ForeignKey("tpc_finance_expenses.id", ondelete="CASCADE"), nullable=False, index=True)
    item_id = Column(Integer, nullable=True)
    item_label = Column(String(255), nullable=True)
    field = Column(String(50), nullable=False)
    old_value = Column(String(255), nullable=True)
    new_value = Column(String(255), nullable=True)
    step = Column(String(20), nullable=True)
    changed_by_user_id = Column(Integer, nullable=True)
    changed_at = Column(DateTime, default=datetime.utcnow, nullable=False)


class StockIssuance(Base):
    """Stock items handed out from the stock keeper's safekeeping to a
    truck (or someone / somewhere else). Voided, never deleted."""

    __tablename__ = "tpc_stock_issuances"

    id = Column(Integer, primary_key=True, index=True)
    particular_id = Column(Integer, ForeignKey("tpc_expense_particulars.id"), nullable=False, index=True)
    qty = Column(Numeric(12, 2), nullable=False)
    vehicle_id = Column(Integer, ForeignKey("tpc_vehicle_units.id"), nullable=True)
    issued_to = Column(String(150), nullable=True)
    issued_on = Column(Date, nullable=False)
    notes = Column(String(255), nullable=True)
    # Average cost each when issued (what the issue costs the truck), why,
    # the work order, who received it, and where it posts.
    unit_cost = Column(Numeric(14, 2), nullable=True)
    reason = Column(String(40), nullable=True)
    work_order_no = Column(String(50), nullable=True)
    received_by_employee_id = Column(Integer, ForeignKey("tpc_employees.id"), nullable=True)
    category_id = Column(Integer, ForeignKey("tpc_expense_categories.id"), nullable=True)
    cost_center_id = Column(Integer, ForeignKey("tpc_expense_cost_centers.id"), nullable=True)
    issued_by_user_id = Column(Integer, nullable=True)
    created_at = Column(DateTime, default=datetime.utcnow, nullable=False)
    voided_at = Column(DateTime, nullable=True)
    voided_by_user_id = Column(Integer, nullable=True)
    void_reason = Column(String(255), nullable=True)

    particular = relationship("ExpenseParticular")
    received_by = relationship("Employee")
    category = relationship("ExpenseCategory")
    cost_center = relationship("ExpenseCostCenter")
