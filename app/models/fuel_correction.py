from datetime import datetime

from sqlalchemy import Column, DateTime, ForeignKey, Integer, Numeric, String, Text
from sqlalchemy.orm import relationship

from app.core.database import Base


class FuelCorrection(Base):
    """Finance corrected a fuel receipt's liters / amount. The original
    values stay here and are never overwritten; rows are never edited
    except for the decision on an adjustment.

    kind: correction -- before the receipt was confirmed, applied at once.
          adjustment -- after it was confirmed (locked); applied only once
                        someone else, or a superadmin, approves it.
    status: applied | pending | rejected"""

    __tablename__ = "tpc_fuel_corrections"

    id = Column(Integer, primary_key=True)
    fuel_request_id = Column(Integer, ForeignKey("tpc_fuel_requests.id"), nullable=False, index=True)
    kind = Column(String(12), nullable=False)
    status = Column(String(12), nullable=False, index=True)

    original_liters = Column(Numeric(10, 2), nullable=True)
    corrected_liters = Column(Numeric(10, 2), nullable=False)
    original_amount = Column(Numeric(12, 2), nullable=True)
    corrected_amount = Column(Numeric(12, 2), nullable=False)
    reason = Column(Text, nullable=False)
    # Supporting document: the driver's receipt at that time.
    receipt_photo_url = Column(String(500), nullable=True)

    corrected_by_user_id = Column(Integer, ForeignKey("tpc_users.id"), nullable=False)
    created_at = Column(DateTime, nullable=False, default=datetime.utcnow)
    decided_by_user_id = Column(Integer, ForeignKey("tpc_users.id"), nullable=True)
    decided_at = Column(DateTime, nullable=True)
    decision_note = Column(Text, nullable=True)

    corrected_by = relationship("User", foreign_keys=[corrected_by_user_id])
    decided_by = relationship("User", foreign_keys=[decided_by_user_id])
