from datetime import datetime

from sqlalchemy import Column, Date, DateTime, ForeignKey, Integer, Numeric, String, Text
from sqlalchemy.orm import relationship

from app.core.database import Base


class NewHireRequest(Base):
    """Applicants -> Send for approval: HR sends a hired applicant with the
    department, position and start date; the HR approver (Org Chart
    "Approve new hires and Work History changes", or a superadmin) fills
    the rate and does the final Convert to Employee. Admin department hires
    are converted by a superadmin only (their rate is superadmin-only).
    See app/services/hr_approvals.py and app/api/hr_approvals.py.

    status: PENDING -> CONVERTED, or REJECTED (with a note; HR can send
    again), or CANCELLED (HR took it back)."""

    __tablename__ = "tpc_new_hire_requests"

    id = Column(Integer, primary_key=True, index=True)
    applicant_id = Column(
        Integer, ForeignKey("tpc_applicants.id", ondelete="CASCADE"), nullable=False, index=True
    )
    status = Column(String(20), nullable=False, default="PENDING", index=True)

    department = Column(String(100), nullable=False)
    position = Column(String(150), nullable=True)
    start_date = Column(Date, nullable=False)
    employment_type = Column(String(20), nullable=True)
    payroll_type = Column(String(20), nullable=True)
    schedule_template_id = Column(Integer, ForeignKey("tpc_schedule_templates.id"), nullable=True)
    # Filled by the approver when converting (kept for the record).
    daily_rate = Column(Numeric(10, 2), nullable=True)
    monthly_basic = Column(Numeric(10, 2), nullable=True)
    monthly_allow = Column(Numeric(10, 2), nullable=True)
    note = Column(Text, nullable=True)

    requested_by_user_id = Column(Integer, ForeignKey("tpc_users.id"), nullable=True)
    requested_at = Column(DateTime, default=datetime.utcnow, nullable=False)
    decided_by_user_id = Column(Integer, ForeignKey("tpc_users.id"), nullable=True)
    decided_at = Column(DateTime, nullable=True)
    decision_note = Column(Text, nullable=True)
    employee_id = Column(Integer, ForeignKey("tpc_employees.id"), nullable=True)

    applicant = relationship("Applicant")
    schedule_template = relationship("ScheduleTemplate")
    requested_by = relationship("User", foreign_keys=[requested_by_user_id])
    decided_by = relationship("User", foreign_keys=[decided_by_user_id])
