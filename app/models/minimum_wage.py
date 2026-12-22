from datetime import datetime

from sqlalchemy import Column, Date, DateTime, Integer, Numeric, String

from app.core.database import Base


class MinimumWage(Base):
    """Minimum daily wage, by effective date (Administrator -> Minimum
    Wage). Payroll uses the latest one on or before a cutoff's end, e.g.
    PhilHealth for per-trip drivers / helpers: wage x 313 / 12."""

    __tablename__ = "tpc_minimum_wages"

    id = Column(Integer, primary_key=True, index=True)
    effective_date = Column(Date, nullable=False, unique=True, index=True)
    daily_wage = Column(Numeric(10, 2), nullable=False)
    area = Column(String(100), nullable=True)  # e.g. Class A Cities
    note = Column(String(255), nullable=True)  # e.g. wage order no.
    created_by_user_id = Column(Integer, nullable=True)
    updated_by_user_id = Column(Integer, nullable=True)
    created_at = Column(DateTime, default=datetime.utcnow, nullable=False)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow, nullable=False)
