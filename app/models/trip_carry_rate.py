"""Succeeding-trip rates after a "carry next rate" first trip.

When a person's FIRST trip of the day is a category with carry_next_rate
ticked (e.g. KA - Key Accounts), their succeeding trips that day pay:
  1. the rate set here for that (first category, succeeding category), in
     effect on the day (latest effective_from <= day), else
  2. the first category's own next rate.
A trip with its own one-off rate keeps it.

Each row is a dated change: amounts are the basic and other (the total is
basic + other), like the category card's Next / Next Other. Blank = falls
back to the first category's next rate for that part. Rows in effect on a
locked payroll day can't be added, changed or removed.

API: app/api/tripProfile/trip_carry_rates.py. Lookup:
app/services/trip_rates.carry_rates_for.
"""

from datetime import datetime

from sqlalchemy import Column, Date, DateTime, ForeignKey, Integer, Numeric, Text
from sqlalchemy.orm import relationship

from app.core.database import Base


class TripCarryRate(Base):
    __tablename__ = "tpc_trip_carry_rates"

    id = Column(Integer, primary_key=True, index=True)
    first_profile_id = Column(Integer, ForeignKey("tpc_trip_rate_profiles.id"), nullable=False, index=True)
    next_profile_id = Column(Integer, ForeignKey("tpc_trip_rate_profiles.id"), nullable=False, index=True)
    effective_from = Column(Date, nullable=False)

    driver_next_basic = Column(Numeric(10, 2), nullable=True)
    driver_next_other = Column(Numeric(10, 2), nullable=True)
    helper_next_basic = Column(Numeric(10, 2), nullable=True)
    helper_next_other = Column(Numeric(10, 2), nullable=True)

    notes = Column(Text, nullable=True)
    created_by_user_id = Column(Integer, ForeignKey("tpc_users.id"), nullable=True)
    created_at = Column(DateTime, default=datetime.utcnow, nullable=False)

    first_profile = relationship("TripRateProfile", foreign_keys=[first_profile_id])
    next_profile = relationship("TripRateProfile", foreign_keys=[next_profile_id])
    created_by = relationship("User", foreign_keys=[created_by_user_id])
