"""SSS / Pag-IBIG loans paid by payroll (Finance -> Loan Amortization).

A loan has the amount borrowed, the monthly amortization and the number
of months to pay. Payroll deducts the amortization every month (split
across the two cutoffs, or on one of them) until monthly amortization x
terms is paid. Each deduction is an EmployeeLoanPayment tagged with the
cutoff, so regenerating a cutoff replaces its payment instead of
deducting twice (same idea as cash advances).
"""

from sqlalchemy import Column, Date, DateTime, ForeignKey, Integer, Numeric, String, Text, func

from app.core.database import Base

LOAN_TYPES = ("SSS", "PAGIBIG")
# When in the month the amortization is taken.
SCHEDULES = ("SPLIT", "FIRST", "SECOND")
# PENDING: a new loan waiting for the Org Chart heads (payroll skips it);
# REJECTED: a head turned it down (fix and resubmit, or delete).
STATUSES = ("PENDING", "ACTIVE", "CANCELLED", "REJECTED")


class EmployeeLoan(Base):
    __tablename__ = "tpc_employee_loans"

    id = Column(Integer, primary_key=True, autoincrement=True)
    employee_id = Column(Integer, nullable=False, index=True)
    loan_type = Column(String(20), nullable=False)  # SSS | PAGIBIG
    reference_no = Column(String(60), nullable=True)
    loan_amount = Column(Numeric(12, 2), nullable=False)
    monthly_amortization = Column(Numeric(12, 2), nullable=False)
    terms_months = Column(Integer, nullable=False)
    # First month payroll deducts (day is ignored).
    start_date = Column(Date, nullable=False)
    deduct_schedule = Column(String(10), nullable=False, default="SPLIT", server_default="SPLIT")
    # Paid before this system took over (an existing loan).
    opening_paid = Column(Numeric(12, 2), nullable=False, default=0, server_default="0")
    status = Column(String(12), nullable=False, default="ACTIVE", server_default="ACTIVE")
    notes = Column(String(300), nullable=True)
    created_by = Column(Integer, nullable=True)
    # Org Chart approval (app/api/loan_amortization.py): the heads with
    # "Loan Amortization" ticked, from the encoder's unit up. Used for a
    # new loan (status PENDING) and for a change to an approved one
    # (pending_changes: the new values as JSON; the loan keeps its current
    # values until the last head approves).
    approval_chain = Column(Text, nullable=True)
    approval_step = Column(Integer, nullable=True)
    approval_log = Column(Text, nullable=True)
    approval_requested_by = Column(Integer, nullable=True)
    pending_changes = Column(Text, nullable=True)
    created_at = Column(DateTime, server_default=func.now())
    updated_at = Column(DateTime, server_default=func.now(), onupdate=func.now())


class EmployeeLoanLog(Base):
    """History of a loan: added, edited, change requested / approved /
    rejected / withdrawn, cancelled / reopened, payments recorded by hand,
    documents added / removed. `changes` is JSON: [{label, from, to}]."""

    __tablename__ = "tpc_employee_loan_logs"

    id = Column(Integer, primary_key=True, autoincrement=True)
    loan_id = Column(Integer, nullable=False, index=True)
    action = Column(String(40), nullable=False)
    changes = Column(Text, nullable=True)
    note = Column(String(300), nullable=True)
    user_id = Column(Integer, nullable=True)
    created_at = Column(DateTime, server_default=func.now())


class EmployeeLoanPayment(Base):
    __tablename__ = "tpc_employee_loan_payments"

    id = Column(Integer, primary_key=True, autoincrement=True)
    loan_id = Column(Integer, ForeignKey("tpc_employee_loans.id", ondelete="CASCADE"), nullable=False, index=True)
    amount = Column(Numeric(12, 2), nullable=False)
    # Set for payroll deductions ("2026-11-01_2026-11-15"); null = recorded by hand.
    cutoff_period = Column(String(50), nullable=True, index=True)
    note = Column(String(200), nullable=True)
    recorded_by = Column(Integer, nullable=True)
    created_at = Column(DateTime, server_default=func.now())
