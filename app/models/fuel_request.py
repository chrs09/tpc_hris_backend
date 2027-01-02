from datetime import datetime

from sqlalchemy import Boolean, Column, DateTime, ForeignKey, Integer, Numeric, String, Text
from sqlalchemy.orm import relationship

from app.core.database import Base


class FuelRequest(Base):
    """A driver's request for fuel (mobile Fuel tab).

    Flow (status):
      pending            driver sent odometer photo + plate number + city
      issued             coordinator admin gave a fuel code + liters
      receipt_submitted  driver uploaded the fuel receipt
      completed          coordinator admin confirmed the receipt
    Org chart: when heads above the driver have "Fuel Request" ticked, a
    pending request first goes up that chain (awaiting_approval=True); the
    fuel code can only be issued once the last head approves. A head who
    rejects it declines it.
    Side exits: `declined` (coordinator admin turned the request down),
    `returned` (receipt sent back -- driver uploads again, same as issued),
    `cancelled` (driver withdrew it while still pending),
    `expired` (the code passed code_expires_at before the driver used it),
    `code_cancelled` (driver dropped an issued code, e.g. changed unit).
    After `expired` / `code_cancelled` the driver can request a new code.
    """

    __tablename__ = "tpc_fuel_requests"

    id = Column(Integer, primary_key=True, index=True)

    user_id = Column(Integer, ForeignKey("tpc_users.id"), nullable=False, index=True)
    employee_id = Column(Integer, ForeignKey("tpc_employees.id"), nullable=True)

    # From the driver
    plate_number = Column(String(50), nullable=False)
    city = Column(String(120), nullable=False)
    odo_photo_url = Column(String(500), nullable=False)
    # Odometer reading (km) typed by the driver, next to the photo.
    # Optional so older app versions can still send requests.
    odometer_reading = Column(Integer, nullable=True)
    # The unit fueled: the driver's assigned unit, the unit of their
    # current trip, or one they picked because their unit is down (see
    # _unit_options in app/api/fuel_requests.py). unit_reason says why
    # when it isn't the assigned unit. Nullable for older rows.
    vehicle_unit_id = Column(Integer, ForeignKey("tpc_vehicle_units.id"), nullable=True, index=True)
    unit_reason = Column(Text, nullable=True)
    # The driver's trip when they asked (in progress, else the next
    # dispatched) -- its lane's usual fuel shows when issuing the code.
    trip_id = Column(Integer, ForeignKey("tpc_trips.id"), nullable=True, index=True)
    # Filed for a yard unit with no assigned driver by a head with "Fuel
    # for yard units" ticked on the Org Chart (e.g. Motorpool head) --
    # not their own unit. One open request per such unit.
    for_yard = Column(Boolean, nullable=False, default=False, server_default="0")

    status = Column(String(30), nullable=False, default="pending", index=True)

    # From the coordinator admin
    fuel_code = Column(String(100), nullable=True)
    liters = Column(Numeric(10, 2), nullable=True)
    issued_by_user_id = Column(Integer, ForeignKey("tpc_users.id"), nullable=True)
    issued_at = Column(DateTime, nullable=True)
    # Set by the coordinator when issuing; past it (still unused) the
    # request becomes `expired` (UTC, like every timestamp column).
    code_expires_at = Column(DateTime, nullable=True)

    # After fueling
    receipt_photo_url = Column(String(500), nullable=True)
    receipt_submitted_at = Column(DateTime, nullable=True)
    # Typed by the driver from the receipt: liters actually pumped and the
    # total amount paid (PHP). Nullable for older rows / app versions.
    actual_liters = Column(Numeric(10, 2), nullable=True)
    actual_price = Column(Numeric(12, 2), nullable=True)

    completed_by_user_id = Column(Integer, ForeignKey("tpc_users.id"), nullable=True)
    completed_at = Column(DateTime, nullable=True)

    # Superadmin closed it without the driver's receipt (e.g. the driver
    # failed to upload the photo) so the driver can request again.
    receipt_override_by_user_id = Column(Integer, ForeignKey("tpc_users.id"), nullable=True)
    receipt_override_at = Column(DateTime, nullable=True)
    receipt_override_reason = Column(Text, nullable=True)

    # Why it was declined, or why the receipt was sent back.
    note = Column(Text, nullable=True)
    # Typed by the person filing the request (optional); the coordinator
    # sees it on Fuel Requests.
    driver_note = Column(Text, nullable=True)

    # Driver cancelled the issued code (Cancel Code in the app).
    code_cancelled_at = Column(DateTime, nullable=True)
    cancel_reason = Column(Text, nullable=True)

    # Org chart approval (app/services/approval_chain.py): head user ids in
    # order, whose turn it is, and the approve/reject log.
    approval_chain = Column(Text, nullable=True)
    approval_step = Column(Integer, nullable=False, default=0, server_default="0")
    approval_log = Column(Text, nullable=True)
    # True while the chain is still approving (no fuel code yet).
    awaiting_approval = Column(Boolean, nullable=False, default=False, server_default="0")

    created_at = Column(DateTime, default=datetime.utcnow, nullable=False)
    updated_at = Column(
        DateTime, default=datetime.utcnow, onupdate=datetime.utcnow, nullable=False
    )

    driver = relationship("User", foreign_keys=[user_id])
    employee = relationship("Employee", foreign_keys=[employee_id])
    vehicle_unit = relationship("VehicleUnit", foreign_keys=[vehicle_unit_id])
    issued_by = relationship("User", foreign_keys=[issued_by_user_id])
    completed_by = relationship("User", foreign_keys=[completed_by_user_id])
    receipt_override_by = relationship("User", foreign_keys=[receipt_override_by_user_id])
    # Finance's corrections of the receipt figures, oldest first.
    corrections = relationship("FuelCorrection", order_by="FuelCorrection.id")
