from datetime import datetime

from sqlalchemy import Column, Date, DateTime, ForeignKey, Integer, Numeric, String, Text
from sqlalchemy.orm import relationship

from app.core.database import Base


class PayrollAdjustmentRun(Base):
    """An adjustment run on a PAID pay run (Payroll -> Pay Runs ->
    + Adjustment): late items ("pahabol") paid right away instead of waiting
    for the next payroll -- e.g. a late trip, missed OT, a correction. The
    paid run and its snapshot stay as they are; this is a separate payout
    with its own lines:

        DRAFT -> FOR_APPROVAL -> APPROVED -> PAID   (CANCELLED from Draft)

    Prepare (Org Chart Payroll -> Prepare) adds the lines and submits;
    Approve approves or returns it to Draft; Release marks it paid. Once
    paid, each employee sees their lines on My Payslips."""

    __tablename__ = "tpc_payroll_adjustment_runs"

    id = Column(Integer, primary_key=True, index=True)
    payroll_run_id = Column(
        Integer, ForeignKey("tpc_payroll_runs.id", ondelete="CASCADE"), nullable=False, index=True
    )
    # Copied from the paid run (payroll group + cutoff).
    department = Column(String(50), nullable=False, index=True)
    cutoff_period = Column(String(50), nullable=False, index=True)
    # 1, 2, ... per paid run ("Adjustment #1").
    number = Column(Integer, nullable=False, default=1)
    pay_date = Column(Date, nullable=True)
    note = Column(String(255), nullable=True)

    status = Column(String(20), nullable=False, default="DRAFT")
    total = Column(Numeric(14, 2), nullable=False, default=0)

    created_by = Column(Integer, nullable=True)
    created_at = Column(DateTime, nullable=False, default=datetime.utcnow)
    submitted_by = Column(Integer, nullable=True)
    submitted_at = Column(DateTime, nullable=True)
    approved_by = Column(Integer, nullable=True)
    approved_at = Column(DateTime, nullable=True)
    paid_by = Column(Integer, nullable=True)
    paid_at = Column(DateTime, nullable=True)
    return_note = Column(String(500), nullable=True)
    # JSON list of {"action", "status", "by", "at", "note"}.
    log = Column(Text, nullable=True)

    lines = relationship(
        "PayrollAdjustmentLine",
        back_populates="run",
        cascade="all, delete-orphan",
        order_by="PayrollAdjustmentLine.id",
    )


class PayrollAdjustmentLine(Base):
    """One employee's addition (+) or deduction (-) on an adjustment run."""

    __tablename__ = "tpc_payroll_adjustment_lines"

    id = Column(Integer, primary_key=True, index=True)
    run_id = Column(
        Integer,
        ForeignKey("tpc_payroll_adjustment_runs.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    employee_id = Column(Integer, ForeignKey("tpc_employees.id"), nullable=False, index=True)
    kind = Column(String(10), nullable=False, default="ADD")  # ADD / DEDUCT
    description = Column(String(255), nullable=False)
    amount = Column(Numeric(12, 2), nullable=False)
    created_by = Column(Integer, nullable=True)
    created_at = Column(DateTime, nullable=False, default=datetime.utcnow)

    run = relationship("PayrollAdjustmentRun", back_populates="lines")
    employee = relationship("Employee")
