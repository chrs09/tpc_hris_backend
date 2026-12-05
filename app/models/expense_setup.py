from datetime import datetime

from sqlalchemy import JSON, Boolean, Column, DateTime, ForeignKey, Integer, String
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
