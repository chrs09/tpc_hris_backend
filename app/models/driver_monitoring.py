"""Driver Availability + Daily Driver Monitoring (Trip Management / HR).

- DriverDayCheck: Operations' action on a driver or helper who didn't check
  out on a work day (Absent / No load / Hold + reason), then HR's
  verification (Confirm / Return / Incident). Confirm only marks it
  verified -- attendance is not changed.
- DriverHold: the person can't be dispatched until it's released (by
  Operations or HR, or by resolving its incident).
- DriverIncident: date, plate number, particulars, estimated damage, actual
  damage later, and an optional route to Trip Charges (an accident charge).

Service: app/services/driver_availability.py. API:
app/api/admin/driver_monitoring.py.
"""

from datetime import datetime

from sqlalchemy import (
    Column,
    Date,
    DateTime,
    ForeignKey,
    Integer,
    Numeric,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.orm import relationship

from app.core.database import Base


class DriverDayCheck(Base):
    __tablename__ = "tpc_driver_day_checks"
    __table_args__ = (UniqueConstraint("employee_id", "day", name="uq_driver_day_check"),)

    id = Column(Integer, primary_key=True, index=True)
    employee_id = Column(Integer, ForeignKey("tpc_employees.id"), nullable=False, index=True)
    day = Column(Date, nullable=False, index=True)

    # Operations: "absent", "no_load" or "hold"
    action = Column(String(20), nullable=False)
    reason = Column(String(50), nullable=False)
    reason_note = Column(Text, nullable=True)
    ops_by_user_id = Column(Integer, ForeignKey("tpc_users.id"), nullable=True)
    ops_at = Column(DateTime, default=datetime.utcnow, nullable=False)

    # "for_hr" -> "confirmed" / "incident", or "returned" (back to Operations)
    status = Column(String(20), nullable=False, default="for_hr", index=True)
    hr_note = Column(Text, nullable=True)
    hr_by_user_id = Column(Integer, ForeignKey("tpc_users.id"), nullable=True)
    hr_at = Column(DateTime, nullable=True)

    hold_id = Column(Integer, ForeignKey("tpc_driver_holds.id"), nullable=True)
    incident_id = Column(Integer, ForeignKey("tpc_driver_incidents.id"), nullable=True)

    employee = relationship("Employee")
    ops_by = relationship("User", foreign_keys=[ops_by_user_id])
    hr_by = relationship("User", foreign_keys=[hr_by_user_id])


class DriverHold(Base):
    __tablename__ = "tpc_driver_holds"

    id = Column(Integer, primary_key=True, index=True)
    employee_id = Column(Integer, ForeignKey("tpc_employees.id"), nullable=False, index=True)
    # "incident", "license", "management" or "others"
    reason = Column(String(30), nullable=False)
    note = Column(Text, nullable=True)
    started_by_user_id = Column(Integer, ForeignKey("tpc_users.id"), nullable=True)
    started_at = Column(DateTime, default=datetime.utcnow, nullable=False)
    released_by_user_id = Column(Integer, ForeignKey("tpc_users.id"), nullable=True)
    released_at = Column(DateTime, nullable=True, index=True)
    release_note = Column(Text, nullable=True)
    incident_id = Column(Integer, ForeignKey("tpc_driver_incidents.id"), nullable=True)

    employee = relationship("Employee")
    started_by = relationship("User", foreign_keys=[started_by_user_id])
    released_by = relationship("User", foreign_keys=[released_by_user_id])


class DriverIncident(Base):
    __tablename__ = "tpc_driver_incidents"

    id = Column(Integer, primary_key=True, index=True)
    employee_id = Column(Integer, ForeignKey("tpc_employees.id"), nullable=False, index=True)
    incident_date = Column(Date, nullable=False)
    plate_number = Column(String(50), nullable=True)
    vehicle_unit_id = Column(Integer, ForeignKey("tpc_vehicle_units.id"), nullable=True)
    trip_id = Column(Integer, ForeignKey("tpc_trips.id"), nullable=True)
    particulars = Column(Text, nullable=False)
    estimated_damage = Column(Numeric(12, 2), nullable=True)
    actual_damage = Column(Numeric(12, 2), nullable=True)
    # "open" -> "resolved"
    status = Column(String(20), nullable=False, default="open", index=True)
    resolution_note = Column(Text, nullable=True)
    trip_charge_id = Column(Integer, ForeignKey("tpc_trip_charges.id"), nullable=True)

    created_by_user_id = Column(Integer, ForeignKey("tpc_users.id"), nullable=True)
    created_at = Column(DateTime, default=datetime.utcnow, nullable=False)
    resolved_by_user_id = Column(Integer, ForeignKey("tpc_users.id"), nullable=True)
    resolved_at = Column(DateTime, nullable=True)

    employee = relationship("Employee")
    trip = relationship("Trip")
    created_by = relationship("User", foreign_keys=[created_by_user_id])
    resolved_by = relationship("User", foreign_keys=[resolved_by_user_id])
