from datetime import datetime

from sqlalchemy import Boolean, Column, Date, DateTime, ForeignKey, Integer, Numeric, String, Text
from sqlalchemy.orm import relationship

from app.core.database import Base


class TripLaneBudget(Base):
    """Trip Management -> Lane Budgets: the usual trip budget of a lane
    (e.g. Wingvan · Coca Cola T1 · Cebu Plant -> Bohol: fuel, tolls,
    meals, shipping ...). Kept by ops / dispatch; Accounting reviews.

    Match fields are optional (blank = any), like Driver Rates lane rules:
    truck type, customer tier, origin hub, destination area or one exact
    location. The most specific active row in effect on the trip date
    wins (app/services/lane_budgets.py). A trip copies it as a snapshot at
    dispatch (TripBudgetSnapshot), so later edits don't change it.

    lines: JSON [{category, description, amount}] -- categories are the
    Trip Expenses ones (fuel, toll, food, parking, shipping, port ...).
    fuel_liters: the usual liters for the lane (shown when issuing a fuel
    code)."""

    __tablename__ = "tpc_trip_lane_budgets"

    id = Column(Integer, primary_key=True, index=True)
    name = Column(String(150), nullable=True)

    truck_type_id = Column(Integer, ForeignKey("tpc_truck_types.id"), nullable=True, index=True)
    customer_tier_id = Column(Integer, ForeignKey("tpc_customer_tiers.id"), nullable=True, index=True)
    origin_store_id = Column(Integer, ForeignKey("tpc_stores.id"), nullable=True, index=True)
    destination_area = Column(String(100), nullable=True, index=True)
    destination_store_id = Column(Integer, ForeignKey("tpc_stores.id"), nullable=True, index=True)

    fuel_liters = Column(Numeric(10, 2), nullable=True)
    lines = Column(Text, nullable=True)

    effective_from = Column(Date, nullable=False, index=True)
    is_active = Column(Boolean, nullable=False, default=True, server_default="1")
    notes = Column(Text, nullable=True)

    created_by = Column(Integer, nullable=True)
    updated_by = Column(Integer, nullable=True)
    created_at = Column(DateTime, nullable=False, default=datetime.utcnow)
    updated_at = Column(DateTime, nullable=False, default=datetime.utcnow, onupdate=datetime.utcnow)

    truck_type = relationship("TruckType")
    customer_tier = relationship("CustomerTier")
    origin_store = relationship("Store", foreign_keys=[origin_store_id])
    destination_store = relationship("Store", foreign_keys=[destination_store_id])


class TripBudgetSnapshot(Base):
    """A trip's budget, copied from its lane budget when it's dispatched
    (or the first time it's needed, for older trips). The baseline for
    the trip budget request (within budget + tolerance = no approval) and
    for budget-vs-actual at liquidation. Never changed by later edits to
    the lane table."""

    __tablename__ = "tpc_trip_budget_snapshots"

    id = Column(Integer, primary_key=True, index=True)
    trip_id = Column(
        Integer, ForeignKey("tpc_trips.id", ondelete="CASCADE"), nullable=False, unique=True, index=True
    )
    lane_budget_id = Column(Integer, ForeignKey("tpc_trip_lane_budgets.id"), nullable=True)
    lane_label = Column(String(300), nullable=True)
    fuel_liters = Column(Numeric(10, 2), nullable=True)
    lines = Column(Text, nullable=True)
    total = Column(Numeric(12, 2), nullable=False, default=0)
    created_at = Column(DateTime, nullable=False, default=datetime.utcnow)

    trip = relationship("Trip")
    lane_budget = relationship("TripLaneBudget")
