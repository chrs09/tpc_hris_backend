from datetime import datetime

from sqlalchemy import Column, DateTime, ForeignKey, Integer, String

from app.core.database import Base


class BlockedShipment(Base):
    """A shipment number a superadmin blocked from payroll (Payroll ->
    Blocked shipments): every trip carrying it is left out of pay runs and
    incentives, for the driver and all helpers -- pay is per trip, so the
    whole trip goes. Matching is by number, so a number blocked before it's
    dispatched blocks the trip that later carries it.

    Active while unblocked_at is NULL; an unblock keeps the row as history
    (app/services/blocked_shipments.py)."""

    __tablename__ = "tpc_blocked_shipments"

    id = Column(Integer, primary_key=True, autoincrement=True)
    shipment_no = Column(String(100), nullable=False, index=True)
    reason = Column(String(1000), nullable=False)
    blocked_by_user_id = Column(Integer, ForeignKey("tpc_users.id"), nullable=True)
    blocked_at = Column(DateTime, nullable=False, default=datetime.utcnow)
    unblocked_at = Column(DateTime, nullable=True, index=True)
    unblocked_by_user_id = Column(Integer, ForeignKey("tpc_users.id"), nullable=True)
    unblock_reason = Column(String(1000), nullable=True)
