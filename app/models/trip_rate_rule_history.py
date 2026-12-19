from datetime import datetime

from sqlalchemy import Column, DateTime, Integer, String, Text

from app.core.database import Base


class TripRateRuleHistory(Base):
    """One row each time a driver rate is added, changed or deleted
    (Trip Category & Rates -> Driver Rates -> History).

    The lane's match keys are copied so a lane's history can be read even
    after its rate rows are deleted, and the names in `label` so it still
    reads right after a store or category is renamed. Kept for good (not
    trimmed like System Logs)."""

    __tablename__ = "tpc_trip_rate_rule_history"

    id = Column(Integer, primary_key=True, index=True)
    # The rate row (no FK -- the row may be deleted).
    rule_id = Column(Integer, nullable=False, index=True)
    action = Column(String(10), nullable=False)  # added / changed / deleted

    # Lane: category + truck + from + to (blank = any).
    trip_rate_profile_id = Column(Integer, nullable=True, index=True)
    truck_type_id = Column(Integer, nullable=True)
    origin_store_id = Column(Integer, nullable=True)
    destination_area = Column(String(100), nullable=True)
    destination_store_id = Column(Integer, nullable=True)
    # Customer rate: the customer (blank = a Driver Rates lane).
    customer_id = Column(Integer, nullable=True, index=True)
    # e.g. "Any · 10wwv · Coca Cola Cebu Plant → Coca Cola Iloilo Bottling Plant"
    label = Column(String(500), nullable=True)

    # JSON {field: [old, new]}. added: old is null; deleted: new is null.
    changes = Column(Text, nullable=True)

    user_id = Column(Integer, nullable=True)
    username = Column(String(50), nullable=True)
    created_at = Column(DateTime, nullable=False, default=datetime.utcnow, index=True)
