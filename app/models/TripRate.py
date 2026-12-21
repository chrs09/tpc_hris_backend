# app/models/trip_rate_profile.py

from datetime import datetime
from sqlalchemy.orm import relationship

from sqlalchemy import (
    Boolean,
    Column,
    DateTime,
    Integer,
    Numeric,
    String,
)

from app.core.database import Base


class TripRateProfile(Base):
    __tablename__ = "tpc_trip_rate_profiles"

    id = Column(Integer, primary_key=True, index=True)

    # NEW: short, stable code used to link Store -> TripRateProfile
    # (e.g. "DP", "KA", "WS"). This is now the single source of truth
    # for trip category codes -- Store no longer defines its own enum.
    code = Column(
        String(20),
        nullable=True,  # nullable for now during rollout; backfill then tighten
        unique=True,
        index=True,
    )

    profile_name = Column(
        String(100),
        nullable=False,
        unique=True,
        index=True,
    )

    helper_count = Column(
        Integer,
        nullable=False,
        default=0,
    )

    driver_first_trip_rate = Column(
        Numeric(10, 2),
        nullable=False,
        default=0,
    )

    # driver_first_trip_rate above is the BASIC; a first trip pays basic +
    # allowance + other (app/services/trip_rates.py adds them up).
    driver_allowance = Column(
        Numeric(10, 2),
        nullable=False,
        default=0,
        server_default="0",
    )

    driver_other = Column(
        Numeric(10, 2),
        nullable=False,
        default=0,
        server_default="0",
    )

    driver_next_trip_rate = Column(
        Numeric(10, 2),
        nullable=False,
        default=0,
    )

    helper_first_trip_rate = Column(
        Numeric(10, 2),
        nullable=False,
        default=0,
    )

    helper_next_trip_rate = Column(
        Numeric(10, 2),
        nullable=False,
        default=0,
    )

    # The "other" part of Driver Next, Helper 1st and Helper Next: added to
    # that rate when a trip is paid, like driver_other on Driver 1st.
    driver_next_other = Column(
        Numeric(10, 2),
        nullable=False,
        default=0,
        server_default="0",
    )

    helper_first_other = Column(
        Numeric(10, 2),
        nullable=False,
        default=0,
        server_default="0",
    )

    helper_next_other = Column(
        Numeric(10, 2),
        nullable=False,
        default=0,
        server_default="0",
    )

    # A 2-helper category when only 1 helper goes: that helper's rates
    # (basic + other, 1st / next). NULL = pay the normal helper rates.
    one_helper_first_trip_rate = Column(Numeric(10, 2), nullable=True)
    one_helper_first_other = Column(Numeric(10, 2), nullable=True)
    one_helper_next_trip_rate = Column(Numeric(10, 2), nullable=True)
    one_helper_next_other = Column(Numeric(10, 2), nullable=True)
    # ...and the driver's on that trip. NULL = the normal driver rates.
    one_helper_driver_first_trip_rate = Column(Numeric(10, 2), nullable=True)
    one_helper_driver_allowance = Column(Numeric(10, 2), nullable=True)
    one_helper_driver_other = Column(Numeric(10, 2), nullable=True)
    one_helper_driver_next_trip_rate = Column(Numeric(10, 2), nullable=True)
    one_helper_driver_next_other = Column(Numeric(10, 2), nullable=True)

    # When the day's FIRST trip is this category, the person's succeeding
    # trips that day pay this category's next rate (driver and helper),
    # whatever their own category -- e.g. KA - Key Accounts. A one-off rate
    # on a trip still wins. Payroll: PayrollList.jsx; driver wallet:
    # app/api/driver/trips.py (_driver_trip_rate).
    carry_next_rate = Column(Boolean, nullable=False, default=False, server_default="0")

    is_active = Column(
        Boolean,
        nullable=False,
        default=True,
        server_default="true",
    )

    created_at = Column(
        DateTime,
        nullable=False,
        default=datetime.utcnow,
    )

    updated_at = Column(
        DateTime,
        nullable=False,
        default=datetime.utcnow,
        onupdate=datetime.utcnow,
    )

    created_by = Column(
        Integer,
        nullable=True,
    )

    updated_by = Column(
        Integer,
        nullable=True,
    )

    trips = relationship(
        "Trip",
        back_populates="trip_rate_profile",
    )

    stores = relationship(
        "Store",
        back_populates="trip_rate_profile",
    )