from datetime import datetime

from sqlalchemy import Column, DateTime, Integer, String

from app.core.database import Base


class ConfidentialView(Base):
    """One reveal of a full bank / ID number: who, whose record, what and
    when (Administrator -> Confidential Views; app/services/confidential.py)."""

    __tablename__ = "tpc_confidential_views"

    id = Column(Integer, primary_key=True, index=True)
    viewed_at = Column(DateTime, default=datetime.utcnow, nullable=False, index=True)
    user_id = Column(Integer, nullable=True, index=True)
    user_name = Column(String(150), nullable=True)
    # "employee" or "applicant"
    subject_type = Column(String(20), nullable=False)
    subject_id = Column(Integer, nullable=False, index=True)
    subject_name = Column(String(200), nullable=True)
    # "bank" / "government" (whole group) or one field, e.g. "sss_number"
    what = Column(String(30), nullable=False)
    # Page it was revealed on (Employee Details, Government Contributions...)
    source = Column(String(60), nullable=True)
