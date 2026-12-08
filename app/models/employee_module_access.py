from datetime import datetime

from sqlalchemy import (
    Boolean,
    Column,
    DateTime,
    ForeignKey,
    Integer,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.orm import relationship

from app.core.database import Base


class EmployeeModuleAccess(Base):
    """Per-employee grant for a single sidebar submodule (e.g.
    "hris.attendance", "trip_management.stores"). Replaces hardcoded
    role-based sidebar gating for the assignable groups (HRIS, Payroll,
    Trip Management, Finance) with an explicit per-employee checklist
    managed on the Module Assignment page. One row per granted submodule;
    absence of a row means no access."""

    __tablename__ = "tpc_employee_module_access"

    id = Column(Integer, primary_key=True, index=True)

    employee_id = Column(
        Integer, ForeignKey("tpc_employees.id", ondelete="CASCADE"), nullable=False
    )

    module_key = Column(String(80), nullable=False)

    # False = view-only: the module opens, but changes (POST/PUT/PATCH/
    # DELETE) are refused -- see require_role_or_module.
    can_edit = Column(Boolean, nullable=False, default=True)

    # Payroll grant only: JSON list of the payroll groups this person may
    # work on; empty / null = every group (app/services/payroll_scope.py).
    payroll_groups = Column(Text, nullable=True)

    # No longer used (Trip Dashboard was limited by hub; now by trip_groups).
    hub_ids = Column(Text, nullable=True)
    # Trip Dashboard grant only: JSON list of "CDC" / "CPDC" -- the trips of
    # those drivers' and helpers' departments; empty / null = every trip
    # (app/services/hub_scope.py).
    trip_groups = Column(Text, nullable=True)

    # Modules that list records people encode (e.g. Finance -> Expense):
    # "all" = see everyone's; null = only the ones they encoded.
    # See app/services/record_scope.py.
    view_scope = Column(String(10), nullable=True)

    granted_by_user_id = Column(Integer, ForeignKey("tpc_users.id"), nullable=True)

    created_at = Column(DateTime, default=datetime.utcnow, nullable=False)

    employee = relationship("Employee", foreign_keys=[employee_id])
    granted_by = relationship("User", foreign_keys=[granted_by_user_id])

    __table_args__ = (
        UniqueConstraint("employee_id", "module_key", name="uq_employee_module"),
    )
