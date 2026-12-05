from sqlalchemy import ForeignKey, Integer, Numeric, String, Text
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.core.database import Base


class FinanceExpenseItem(Base):
    __tablename__ = "tpc_finance_expense_items"

    id: Mapped[int] = mapped_column(
        Integer,
        primary_key=True,
        index=True,
    )

    expense_id: Mapped[int] = mapped_column(
        ForeignKey("tpc_finance_expenses.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )

    particulars: Mapped[str | None] = mapped_column(
        Text,
        nullable=True,
    )

    qty: Mapped[float] = mapped_column(
        Numeric(12, 2),
        nullable=False,
        default=1,
    )

    unit: Mapped[str | None] = mapped_column(
        String(50),
        nullable=True,
    )

    unit_price: Mapped[float | None] = mapped_column(
        Numeric(14, 2),
        nullable=True,
    )

    amount: Mapped[float | None] = mapped_column(
        Numeric(14, 2),
        nullable=True,
    )
    # ==============================
    # CHARGE (per line): expense category, what it's charged to
    # (trip / truck / stock_item / cost_center) and the trip, truck or
    # cost center. Defaults come from the particular and its category.
    # ==============================

    particular_id: Mapped[int | None] = mapped_column(
        ForeignKey("tpc_expense_particulars.id"), nullable=True, index=True
    )
    category_id: Mapped[int | None] = mapped_column(
        ForeignKey("tpc_expense_categories.id"), nullable=True
    )
    charged_to: Mapped[str | None] = mapped_column(String(20), nullable=True)
    cost_center_id: Mapped[int | None] = mapped_column(
        ForeignKey("tpc_expense_cost_centers.id"), nullable=True
    )
    vehicle_id: Mapped[int | None] = mapped_column(
        ForeignKey("tpc_vehicle_units.id"), nullable=True
    )
    trip_ref: Mapped[str | None] = mapped_column(String(100), nullable=True)

    expense: Mapped["FinanceExpense"] = relationship(
        "FinanceExpense",
        back_populates="items",
    )
    # Names for the charge (one query with the line, no lazy loads per row).
    category = relationship("ExpenseCategory", lazy="joined")
    cost_center = relationship("ExpenseCostCenter", lazy="joined")
    vehicle = relationship("VehicleUnit", lazy="joined")
