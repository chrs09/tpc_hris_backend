from datetime import datetime

from sqlalchemy import Column, DateTime, ForeignKey, Integer, String
from app.core.field_crypto import EncryptedString

from app.core.database import Base


class GovNumberChange(Base):
    """Who encoded / changed an employee's SSS, PhilHealth, Pag-IBIG or TIN
    number, and when (HRIS -> Government Contributions shows it; written by
    app/services/gov_number_log.py from that page and Employee Details)."""

    __tablename__ = "tpc_gov_number_changes"

    id = Column(Integer, primary_key=True, index=True)
    employee_id = Column(
        Integer, ForeignKey("tpc_employees.id", ondelete="CASCADE"), nullable=False, index=True
    )
    # sss_number / philhealth_number / pagibig_number / tin_number
    field = Column(String(30), nullable=False)
    old_value = Column(EncryptedString(), nullable=True)  # encrypted (app/core/field_crypto.py)
    new_value = Column(EncryptedString(), nullable=True)  # encrypted (app/core/field_crypto.py)
    # Where it was typed: "Government Contributions" or "Employee Details".
    source = Column(String(40), nullable=True)
    changed_by_user_id = Column(Integer, ForeignKey("tpc_users.id", ondelete="SET NULL"), nullable=True)
    # Copied so the log still reads right after the account is renamed.
    changed_by_name = Column(String(150), nullable=True)
    changed_at = Column(DateTime, default=datetime.utcnow, nullable=False, index=True)
