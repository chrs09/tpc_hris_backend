# app/api/driver/trips.py

import json
import re
import secrets
import logging
import sys
from logging.handlers import RotatingFileHandler
from pathlib import Path
from fastapi import APIRouter, Depends, HTTPException, UploadFile, File, Form, Query, Request
from sqlalchemy.orm import Session, joinedload
from datetime import datetime, timedelta
from pydantic import BaseModel
from typing import List

from app.core.database import get_db
from app.utils.response import api_response
from app.schemas.trip import LocationRequest
from app.core.dependencies import get_current_user, require_role_or_module
from app.models.user import User, UserRole
from app.models.trips import Trip, TripStatus
from app.models.trip_finance_review import TripFinanceReview, FinanceReviewStatus
from app.models.trip_stops import TripStop, StopStatus
from app.models.stores import Store
from app.models.trip_helper import TripHelper
from app.models.trip_bypass_log import TripBypassLog
from app.models.employees import Employee
from app.models.files import File as FileModel
from app.services.file_service import FileService
from app.models.gps_log import GPSLog
from app.models.vehicle_unit import VehicleUnit
from app.models.TripRate import TripRateProfile
from app.models.trip_models import GPSActionType
from app.models.app_setting import AppSetting
from app.services.gps_service import calculate_distance_meters, find_nearest_store
from app.services.notification_service import create_notification
from app.services.route_ride import busy_on_trip, my_role, on_my_trip, riders_of
from app.services.trip_rates import (
    LANE_RATE_LABEL,
    carry_rates_for,
    category_label,
    load_carry_rates,
    load_rules,
    resolve_trip_rates,
)
from app.services.vehicle_assignment import check_unit_for_trip
from app.services.customer_tiers import plan_trip
from app.services.trip_source import trip_helpers
from app.services.user_roles import (
    check_trip_crew,
    driver_employee_ids,
    driver_user_condition,
    driving_now,
    is_also_helper,
    is_driver_as_helper,
    out_as_helper,
)
from app.services.trip_payroll_service import (
    to_ph,
    now_ph,
    period_key,
    period_bounds,
    next_period_key,
    parse_cutoff_value,
)

router = APIRouter(prefix="/driver/trips", tags=["Driver Trips"])

# Roles that can start a trip on behalf of a driver instead of themselves
# (e.g. the driver checks in on their own phone afterward). Mirrors
# get_current_trip_manager in app/core/dependencies.py.
TRIP_MANAGER_ROLES = {"admin", "superadmin", "coordinator_admin", "coordinator"}

# Dispatching (web Trip Assignment / mobile Assign Trip): a trip manager
# role, or an Org Chart grant of Trip Assignment ("Can edit: No" blocks).
_require_dispatch = require_role_or_module(
    roles=sorted(TRIP_MANAGER_ROLES), module_key="trip_management.trip_assignment"
)


def _can_dispatch(db: Session, user: User) -> bool:
    try:
        _require_dispatch(None, user, db)
        return True
    except HTTPException:
        return False


# One-off / special trip rates: superadmin, or someone ticked on the Org
# Chart (Trip Dispatch -> "Set one-off rates", Can edit: Yes). A role
# alone (coordinator, coordinator_admin) never grants it.
ONE_OFF_RATE_KEY = "trip_management.one_off_rate"


def can_set_one_off_rate(db: Session, user: User) -> bool:
    from app.core.dependencies import has_editable_grant

    return has_editable_grant(db, user, [ONE_OFF_RATE_KEY])


def _ensure_one_off_rate(db: Session, user: User) -> None:
    if not can_set_one_off_rate(db, user):
        raise HTTPException(
            status_code=403,
            detail="Only a superadmin or someone allowed on the Org Chart can set one-off rates.",
        )

# A trip can cover multiple delivery stores (the coordinator picks them
# all at dispatch time) -- capped to keep a single trip/route sane.
MAX_PLANNED_STOPS = 20

# A single truck/trip can carry multiple shipments (e.g. several
# DRs/manifests loaded together) -- capped for the same reason.
MAX_SHIPMENT_NUMBERS = 10


# Shipment numbers are exactly 8 digits (no letters or symbols).
SHIPMENT_NUMBER_RE = re.compile(r"\d{8}")


def _invalid_shipment_number(numbers: list[str]) -> str | None:
    """First shipment number that isn't exactly 8 digits, or None."""
    return next((n for n in numbers if not SHIPMENT_NUMBER_RE.fullmatch(n)), None)


def _load_shipment_numbers(trip: Trip) -> list[str]:
    """A trip's shipment numbers, parsed from Trip.shipment_numbers (JSON
    list) when present, falling back to Trip.ticket_no as a single-item
    list for legacy trips dispatched before multi-shipment support."""
    if trip.shipment_numbers:
        try:
            return [str(x) for x in json.loads(trip.shipment_numbers)]
        except Exception:
            pass
    return [trip.ticket_no] if trip.ticket_no else []


def _store_ids(value) -> list[int]:
    """A shipment's stores: a list of ids, or one id (trips paired before
    a shipment could go to several stores, and the mobile dispatch form)."""
    if value in (None, ""):
        return []
    if isinstance(value, (list, tuple)):
        return [int(v) for v in value if v not in (None, "")]
    return [int(value)]


def _parse_shipment_stores(
    raw, shipment_numbers: list[str], destination_ids: list[int]
) -> dict[str, list[int]]:
    """Which destination(s) each shipment number goes to, from the
    dispatch form's JSON {"<shipment no>": [<store id>, ...]} (or one id).
    One destination: every shipment goes there. Several: each shipment
    needs at least one; a shipment can cover several stores. Ids are kept
    in the trip's store order."""
    if len(destination_ids) == 1:
        return {n: [destination_ids[0]] for n in shipment_numbers}
    try:
        pairs = json.loads(raw) if isinstance(raw, str) and raw.strip() else (raw or {})
        pairs = {str(k).strip(): set(_store_ids(v)) for k, v in dict(pairs).items()}
    except (TypeError, ValueError):
        raise HTTPException(status_code=400, detail="Invalid shipment store format.")
    result = {}
    for number in shipment_numbers:
        store_ids = pairs.get(number)
        if not store_ids:
            raise HTTPException(
                status_code=400,
                detail=f'Pick the store(s) for shipment number "{number}".',
            )
        if not store_ids <= set(destination_ids):
            raise HTTPException(
                status_code=400,
                detail=f'Shipment number "{number}" must go to the trip\'s stores.',
            )
        result[number] = [sid for sid in destination_ids if sid in store_ids]
    return result


def _load_shipment_stores(trip: Trip) -> dict[str, list[int]]:
    if not trip.shipment_stores:
        return {}
    try:
        return {str(k): _store_ids(v) for k, v in json.loads(trip.shipment_stores).items()}
    except Exception:
        return {}


def shipments_for_store(trip: Trip, store_id: int | None) -> list[str]:
    """Shipment numbers going to this store. Trips dispatched before
    shipments were paired with stores show all the trip's numbers."""
    pairs = _load_shipment_stores(trip)
    numbers = _load_shipment_numbers(trip)
    if not pairs:
        return numbers
    return [n for n in numbers if store_id in pairs.get(n, [])]


def _load_planned_store_ids(trip: Trip) -> list[int]:
    if not trip.planned_store_ids:
        return []
    try:
        return [int(x) for x in json.loads(trip.planned_store_ids)]
    except Exception:
        return []


def _delivered_store_ids(db: Session, trip_id: int) -> set[int]:
    rows = (
        db.query(TripStop.store_id)
        .filter(
            TripStop.trip_id == trip_id,
            TripStop.status == StopStatus.DELIVERED,
            TripStop.store_id.isnot(None),
        )
        .all()
    )
    return {r[0] for r in rows}


def _role_value(role) -> str:
    return role.value if hasattr(role, "value") else str(role)


def _geofence_label(store, distance: float | None, outside_range: bool = False) -> str | None:
    """A short "<place> (<distance>m)" label burned into a photo's
    watermark alongside the timestamp, so the stored image also carries a
    rough record of where it was taken."""
    if not store:
        return None
    label = store.name
    if distance is not None and distance != float("inf"):
        label += f" ({int(distance)}m)"
    if outside_range:
        label += " - outside range"
    return label


def _person_name(user) -> str:
    emp = getattr(user, "employee", None)
    if emp and (emp.first_name or emp.last_name):
        return " ".join(f"{emp.first_name or ''} {emp.last_name or ''}".split())
    return user.username


def _generate_trip_code(db: Session, start_time: datetime) -> str:
    """Auto-generated, human-readable trip reference: "YYYYMM-00001",
    sequential per PH-local calendar month (resets to 00001 each new
    month) -- distinct from Trip.id (the DB primary key) and
    Trip.ticket_no (freely typed, only known after Checkout). Reads the
    highest existing code for the month and increments it; the column's
    unique index is the real safety net against a collision under
    concurrent trip creation (would surface as a rare, retryable DB
    error rather than a silent duplicate) -- trip creation isn't
    frequent/concurrent enough here to warrant a dedicated counter
    table."""
    period = to_ph(start_time).strftime("%Y%m")
    prefix = f"{period}-"

    last_code = (
        db.query(Trip.trip_code)
        .filter(Trip.trip_code.like(f"{prefix}%"))
        .order_by(Trip.trip_code.desc())
        .first()
    )

    next_number = 1
    if last_code and last_code[0]:
        try:
            next_number = int(last_code[0].split("-")[1]) + 1
        except (IndexError, ValueError):
            next_number = 1

    return f"{prefix}{next_number:05d}"


# Special trips (Dispatch -> "Special Trip"): no shipment numbers; the trip
# gets an "ST-########" code instead, used as its trip code and in place of
# the shipment number everywhere one is shown.
SPECIAL_TRIP_PREFIX = "ST-"


def is_special_trip(trip: Trip) -> bool:
    return (trip.trip_code or "").startswith(SPECIAL_TRIP_PREFIX)


def _generate_special_trip_code(db: Session) -> str:
    """ "ST-" + 8 random digits, not used by any trip yet."""
    for _ in range(20):
        code = f"{SPECIAL_TRIP_PREFIX}{secrets.randbelow(10**8):08d}"
        taken = (
            db.query(Trip.id)
            .filter((Trip.trip_code == code) | (Trip.ticket_no == code))
            .first()
        )
        if not taken:
            return code
    raise HTTPException(status_code=500, detail="Could not generate a special trip code. Try again.")


def _parse_special_rate(value, who: str):
    """A typed special trip rate: blank -> None, else a number >= 0."""
    text = str(value if value is not None else "").replace(",", "").strip()
    if not text:
        return None
    try:
        amount = round(float(text), 2)
    except ValueError:
        raise HTTPException(status_code=400, detail=f"The {who} rate must be a number.")
    if amount < 0 or amount > 100000:
        raise HTTPException(status_code=400, detail=f"The {who} rate must be between 0 and 100,000.")
    return amount


def _helper_departments_for(driver_department: str | None) -> list[str]:
    """Which Employee.department values count as eligible helpers for a
    driver in the given department. CpdcDriver/CdcDriver each draw from
    their own dedicated helper department; every other driver department
    (WingvanDriver, Dumptruck, Motorpool, Labor, etc.) shares the combined
    Cdc/Cpdc helper pool instead of needing a department-specific one."""
    if driver_department == "CpdcDriver":
        return ["CpdcHelper"]
    if driver_department == "CdcDriver":
        return ["CdcHelper"]
    return ["CdcHelper", "CpdcHelper"]

# Hub/origin locations (yard, plant, satellite offices) used to be
# identified here by a hardcoded set of store names. They're now marked
# with Store.is_hub (see app/models/stores.py) and looked up with a plain
# `Store.is_hub.is_(True)` filter wherever this used to be referenced --
# see get_available_stores() and complete_trip() below.

# =========================
# DRIVER TRIP LOGGER
# =========================

BASE_DIR = Path(__file__).resolve().parents[3]

LOG_DIR = BASE_DIR / "logs"
LOG_DIR.mkdir(exist_ok=True)

logger = logging.getLogger("driver.trips")
logger.setLevel(logging.INFO)

if not logger.handlers:

    log_file = LOG_DIR / "driver_trip_tracking.log"

    handler = RotatingFileHandler(
        log_file,
        maxBytes=5 * 1024 * 1024,  # 5 MB
        backupCount=5,
        encoding="utf-8",
    )

    formatter = logging.Formatter("%(asctime)s | %(levelname)s | %(message)s")

    handler.setFormatter(formatter)

    logger.addHandler(handler)

    logger.propagate = False

# =========================
# GPS TRAFFIC BYTE LOGGER
# =========================

gps_traffic_logger = logging.getLogger("driver.gps_traffic")
gps_traffic_logger.setLevel(logging.INFO)

if not gps_traffic_logger.handlers:

    traffic_log_file = LOG_DIR / "gps_traffic.log"

    traffic_handler = RotatingFileHandler(
        traffic_log_file,
        maxBytes=5 * 1024 * 1024,  # 5 MB
        backupCount=5,
        encoding="utf-8",
    )

    traffic_formatter = logging.Formatter(
        "%(asctime)s | %(message)s"
    )

    traffic_handler.setFormatter(traffic_formatter)

    gps_traffic_logger.addHandler(traffic_handler)

    gps_traffic_logger.propagate = False


# =========================
# WALLET DEBUG LOGGER (terminal, JSON)
# =========================
# Separate from `logger` above (which only writes to a file). This one
# prints a single JSON object per line straight to stdout so you can
# watch what the wallet endpoints matched/computed live in the terminal
# while testing, e.g.:
#   tail -f your_terminal | grep '"event": "wallet' (or just watch it scroll)
wallet_logger = logging.getLogger("driver.wallet")
wallet_logger.setLevel(logging.INFO)

if not wallet_logger.handlers:

    stream_handler = logging.StreamHandler(sys.stdout)

    # Bare message only -- we already put everything (timestamp included)
    # into the JSON payload itself, so the line stays valid/parseable JSON.
    stream_handler.setFormatter(logging.Formatter("%(message)s"))

    wallet_logger.addHandler(stream_handler)

    wallet_logger.propagate = False


def log_wallet_event(event: str, **fields):
    """Emit one JSON line to the terminal for wallet debugging."""
    payload = {
        "event": event,
        "timestamp": datetime.utcnow().isoformat() + "Z",
        **fields,
    }
    wallet_logger.info(json.dumps(payload, default=str))


class StartTripRequest(BaseModel):
    lat: float
    long: float
    ticket_no: str
    helper_ids: List[int] = []


class CheckInRequest(BaseModel):
    lat: float
    long: float


class AddHelperRequest(BaseModel):
    helper_ids: List[int]


class TrackLocationRequest(BaseModel):
    lat: float
    long: float
    accuracy: float | None = None
    speed: float | None = None
    created_at: datetime | None = None


# =========================
# GET AVAILABLE HELPERS
# =========================
@router.get("/available-helpers")
def get_available_helpers(
    driver_id: int | None = Query(None),
    # Dispatch's "Driver as Helper" switch: also list drivers (rare).
    include_drivers: bool = Query(False),
    # Editing a finished trip's helpers: everyone, even those out on a
    # trip right now (it's about the past). Dispatchers only.
    include_busy: bool = Query(False),
    db: Session = Depends(get_db),
    current_user=Depends(get_current_user),
):
    include_busy = include_busy and _can_dispatch(db, current_user)
    # ---------------------------------------
    # 1️⃣ Get Driver Employee Record
    #
    # driver_id is only honored for a trip manager looking up helpers on
    # behalf of a driver (see start_trip's bypass) -- a plain driver always
    # gets helpers for their own department regardless of what's passed.
    # ---------------------------------------
    employee_id = current_user.employee_id

    if driver_id and _can_dispatch(db, current_user):
        target_user = (
            db.query(User)
            .filter(User.id == driver_id, driver_user_condition())
            .first()
        )
        if not target_user:
            raise HTTPException(status_code=400, detail="Selected driver not found.")
        employee_id = target_user.employee_id

    driver_employee = (
        db.query(Employee).filter(Employee.id == employee_id).first()
    )

    if not driver_employee:
        raise HTTPException(status_code=400, detail="Driver employee record not found.")

    # ---------------------------------------
    # 2️⃣ Determine Allowed Helper Department(s)
    # ---------------------------------------
    required_departments = _helper_departments_for(driver_employee.department)

    # ---------------------------------------
    # 3️⃣ Get Available Helpers
    # ---------------------------------------
    from sqlalchemy import and_, or_

    helper_filters = [
        or_(
            and_(Employee.position == "HELPER", Employee.department.in_(required_departments)),
            # Ticked "Also works as helper" (e.g. a Motorpool mechanic).
            Employee.also_helper.is_(True),
        ),
        Employee.is_active == 1,
        # Not the driver themselves (a relief driver is a helper too).
        Employee.id != employee_id,
    ]
    if not include_busy:
        helper_filters += [
            Employee.is_available == 1,
            # Nor a relief driver who is driving a trip right now.
            ~Employee.id.in_(
                db.query(User.employee_id)
                .join(Trip, Trip.driver_id == User.id)
                .filter(
                    User.employee_id.isnot(None),
                    Trip.status.in_([TripStatus.ASSIGNED, TripStatus.ACTIVE]),
                )
            ),
        ]
    helpers = (
        db.query(Employee)
        .filter(*helper_filters)
        .order_by(Employee.first_name.asc())
        .all()
    )
    if not include_busy:
        # Driver Monitoring: on hold or on approved leave today.
        from app.services.driver_availability import blocked_ids

        blocked = blocked_ids(db, [h.id for h in helpers])
        helpers = [h for h in helpers if h.id not in blocked]

    # A dispatcher limited to CDC / CPDC (Org Chart) picks from those, plus
    # anyone ticked "Also works as helper" (they go with any driver).
    allowed = None
    if _can_dispatch(db, current_user):
        from app.services.hub_scope import allowed_trip_groups, can_pick_helper, in_groups

        allowed = allowed_trip_groups(db, current_user)
    if allowed is not None:
        helpers = [h for h in helpers if is_also_helper(h) or can_pick_helper(h, allowed)]

    # ---------------------------------------
    # 4️⃣ Return Clean Response
    # ---------------------------------------
    result = [
        {
            "id": helper.id,
            "first_name": helper.first_name,
            "last_name": helper.last_name,
            "department": helper.department,
            "also_helper": is_also_helper(helper),
        }
        for helper in helpers
    ]

    # Driver as Helper: only for dispatch, never the driver's own app.
    if include_drivers and _can_dispatch(db, current_user):
        driver_ids = driver_employee_ids(db) - {employee_id}
        drivers = (
            db.query(Employee)
            .filter(Employee.id.in_(driver_ids or {0}), Employee.is_active == 1)
            .order_by(Employee.first_name.asc())
            .all()
        )
        if allowed is not None:
            drivers = [d for d in drivers if in_groups(d, allowed)]
        busy = {
            **driving_now(db, [d.id for d in drivers]),
            **out_as_helper(db, [d.id for d in drivers]),
        }
        result += [
            {
                "id": d.id,
                "first_name": d.first_name,
                "last_name": d.last_name,
                "department": d.department,
                "is_driver": True,
                # Shown greyed out with the trip they're on.
                "busy_trip": busy.get(d.id),
            }
            for d in drivers
        ]
    return result


# =========================
# GET AVAILABLE VEHICLE
# =========================
@router.get("/available-vehicles")
def get_available_vehicles(
    db: Session = Depends(get_db),
    current_user=Depends(get_current_user),
):

    vehicles = (
        db.query(VehicleUnit)
        .filter(
            VehicleUnit.is_active.is_(True),
            VehicleUnit.is_available.is_(True),
            # Breakdown / maintenance / hold / retired can't be dispatched.
            VehicleUnit.fleet_status == "available",
        )
        .order_by(VehicleUnit.unit_code.asc())
        .all()
    )

    return [
        {
            "id": vehicle.id,
            "unit_code": vehicle.unit_code,
            "plate_number": vehicle.plate_number,
            "description": vehicle.description,
        }
        for vehicle in vehicles
    ]


# =========================
# GET TRIP RATES
# =========================
@router.get("/trip-rate-profiles")
def get_trip_rate_profiles(
    db: Session = Depends(get_db),
    current_user=Depends(get_current_user),
):

    profiles = (
        db.query(TripRateProfile)
        .filter(TripRateProfile.is_active.is_(True))
        .order_by(TripRateProfile.profile_name.asc())
        .all()
    )

    return [
        {
            "id": profile.id,
            "profile_name": profile.profile_name,
            "helper_count": profile.helper_count,
        }
        for profile in profiles
    ]



# =========================
# GET AVAILABLE STORES
# =========================

@router.get("/available-stores")
def get_available_stores(
    db: Session = Depends(get_db),
    current_user=Depends(get_current_user),
):
    """List stores a driver can pick as a delivery destination when
    starting a trip. Hub/origin locations (Store.is_hub) are excluded --
    a driver delivers TO a store, not to a hub, so hubs don't belong in
    this dropdown."""
    stores = db.query(Store).order_by(Store.name.asc()).all()

    results = []

    for store in stores:
        if store.is_hub:
            continue

        # Preferred path: direct FK, set by the migration/backfill or by
        # the updated create_store/update_store endpoints going forward.
        if store.trip_rate_profile_id and store.trip_rate_profile:
            profile = store.trip_rate_profile

            results.append(
                {
                    "id": store.id,
                    "name": store.name,
                    "latitude": store.latitude,
                    "longitude": store.longitude,
                    "allowed_radius_meters": store.allowed_radius_meters,
                    "trip_rate_profile_id": profile.id,
                    "profile_name": profile.profile_name,
                    "helper_count": store.required_helper,
                }
            )
            continue

        # Fallback path: legacy stores not yet backfilled. Remove this
        # branch once every store has trip_rate_profile_id populated
        # (check with the audit query in the migration notes).
        results.append(
            {
                "id": store.id,
                "name": store.name,
                "latitude": store.latitude,
                "longitude": store.longitude,
                "allowed_radius_meters": store.allowed_radius_meters,
                "trip_rate_profile_id": None,
                "profile_name": None,
                "helper_count": store.required_helper,
            }
        )

    return results
# =========================
# GET ACTIVE TRIP
# =========================
@router.get("/active")
def get_active_trip(
    db: Session = Depends(get_db),
    current_user=Depends(get_current_user),
):
    # =========================
    # 1️⃣ Get Active Trip
    # =========================
    trip = (
        db.query(Trip)
        .filter(
            on_my_trip(current_user.id),
            Trip.status.in_([TripStatus.ASSIGNED, TripStatus.ACTIVE]),
        )
        .order_by(Trip.id.desc())
        .first()
    )

    if not trip:
        return {
            "active_trip": None,
            "latest_stop": None,
            "has_open_stop": False,
        }

    # =========================
    # 2️⃣ Get Origin / Destination Store
    # =========================
    origin_store = db.query(Store).filter(Store.id == trip.origin_store_id).first()
    destination_store = (
        db.query(Store).filter(Store.id == trip.destination_store_id).first()
        if trip.destination_store_id
        else None
    )

    # =========================
    # 3️⃣ Get Latest Stop
    # =========================
    latest_stop = (
        db.query(TripStop)
        .filter(TripStop.trip_id == trip.id)
        .order_by(TripStop.id.desc())
        .first()
    )

    # A stop is "open" (blocks starting a new one) until it's been
    # marked DELIVERED -- CHECKED_IN and UNLOADING are both mid-visit.
    has_open_stop = (
        True
        if latest_stop and latest_stop.status != StopStatus.DELIVERED
        else False
    )

    # =========================
    # 4️⃣ Build Latest Stop Data
    # =========================
    latest_stop_data = None

    if latest_stop:
        stop_store = None

        if latest_stop.store_id:
            stop_store = (
                db.query(Store).filter(Store.id == latest_stop.store_id).first()
            )

        latest_stop_data = {
            "id": latest_stop.id,
            "trip_id": latest_stop.trip_id,
            "store_id": latest_stop.store_id,
            "store_name": stop_store.name if stop_store else "Unknown Location",
            "status": (
                latest_stop.status.value
                if hasattr(latest_stop.status, "value")
                else latest_stop.status
            ),
            "check_in_time": latest_stop.check_in_time,
            "check_out_time": latest_stop.check_out_time,
            "lat_in": latest_stop.lat_in,
            "long_in": latest_stop.long_in,
            "lat_out": latest_stop.lat_out,
            "long_out": latest_stop.long_out,
            "requires_review": latest_stop.requires_review,
            "created_at": latest_stop.created_at,
        }

    # =========================
    # 4️⃣.5 Multi-store progress (coordinator picks 1-20 stores at
    # dispatch; the driver visits each in turn -- see
    # Trip.planned_store_ids).
    # =========================
    planned_ids = _load_planned_store_ids(trip)
    delivered_ids = _delivered_store_ids(db, trip.id) if planned_ids else set()
    planned_stores_data = []
    if planned_ids:
        stores_by_id = {
            store.id: store
            for store in db.query(Store).filter(Store.id.in_(planned_ids)).all()
        }
        planned_stores_data = [
            {
                "store_id": sid,
                "store_name": stores_by_id[sid].name if sid in stores_by_id else None,
                "delivered": sid in delivered_ids,
                # For the app's Navigate button (Google Maps directions).
                "latitude": (
                    float(stores_by_id[sid].latitude)
                    if sid in stores_by_id and stores_by_id[sid].latitude is not None
                    else None
                ),
                "longitude": (
                    float(stores_by_id[sid].longitude)
                    if sid in stores_by_id and stores_by_id[sid].longitude is not None
                    else None
                ),
            }
            for sid in planned_ids
        ]

    # =========================
    # 5️⃣ Build Active Trip Data
    # =========================
    active_rates = resolve_trip_rates(
        trip, to_ph(trip.start_time or trip.created_at).date(), load_rules(db)
    )
    active_trip_data = {
        "id": trip.id,
        "driver_id": trip.driver_id,
        "ticket_no": trip.ticket_no,
        "current_step": trip.current_step,
        "odometer_reading": trip.odometer_reading,
        "planned_stores": planned_stores_data,
        "total_stops": len(planned_ids) if planned_ids else None,
        "completed_stops": len(delivered_ids) if planned_ids else None,
        "has_more_stops": (
            len(delivered_ids) < len(planned_ids) if planned_ids else None
        ),
        "vehicle": (
            {
                "id": trip.vehicle_unit.id,
                "unit_code": trip.vehicle_unit.unit_code,
                "plate_number": trip.vehicle_unit.plate_number,
                "description": trip.vehicle_unit.description,
            }
            if trip.vehicle_unit
            else None
        ),
        # A lane-rate trip may have no category: id None, "Lane rate".
        "trip_rate_profile": {
            "id": trip.trip_rate_profile_id,
            "profile_name": category_label(trip),
            "helper_count": (
                trip.trip_rate_profile.helper_count if trip.trip_rate_profile else 0
            ),
            # This trip's own rate (truck type / lane / effective date
            # rules applied) -- app/services/trip_rates.py.
            "driver_first_trip_rate": active_rates["driver_first_trip_rate"],
            "driver_next_trip_rate": active_rates["driver_next_trip_rate"],
        },
        "status": trip.status.value if hasattr(trip.status, "value") else trip.status,
        # Route ride: "route_rider" = this user rides along (can do every
        # step; GPS is tracked from the driver's phone).
        "my_role": my_role(trip, current_user.id),
        "driver_name": _person_name(trip.driver) if trip.driver else None,
        # Helpers assigned to this trip (shown on the phone's Active Trip).
        "helpers": trip_helpers(db, [trip.id]).get(trip.id, []),
        "route_rider_names": [
            _person_name(ride.rider) for ride in riders_of(db, [trip.id]).get(trip.id, []) if ride.rider
        ],
        "origin_store_id": trip.origin_store_id,
        "origin_name": origin_store.name if origin_store else "N/A",
        "destination_store_id": trip.destination_store_id,
        "destination_name": destination_store.name if destination_store else None,
        "start_time": trip.start_time,
        "end_time": trip.end_time,
        "created_at": trip.created_at,
    }

    # =========================
    # 6️⃣ Final Response
    # =========================
    return api_response({
        "active_trip": active_trip_data,
        "latest_stop": latest_stop_data,
        "has_open_stop": has_open_stop,
    })


# =========================
# DISPATCH TRIP (coordinator-only -- assigns driver + vehicle + hub)
# =========================
@router.post("/dispatch")
def dispatch_trip(
    driver_id: int = Form(...),
    vehicle_unit_id: int = Form(...),
    origin_store_id: int = Form(...),
    destination_store_ids: str = Form(...),
    # Customer Chart: the tier picked on Trip Dispatch (checked against
    # the first destination's tier). Optional for older clients.
    customer_tier_id: int | None = Form(None),
    # Not needed for a special trip (is_special) -- it gets an ST- code.
    shipment_no: str = Form("[]"),
    # JSON {"<shipment no>": <store id>}; required with 2+ stores.
    shipment_stores: str = Form(""),
    helper_ids: str = Form("[]"),
    # Unit other than the driver's own: why (see vehicle_assignment.py).
    unit_reason_type: str = Form(""),
    unit_reason_note: str = Form(""),
    # Label for reports only.
    is_urgent: bool = Form(False),
    # Special trip: no shipment numbers, auto "ST-########" code.
    is_special: bool = Form(False),
    # Special trip only: its rate per trip for the driver / each helper
    # (blank = the category / lane rate), and why.
    special_driver_rate: str = Form(""),
    special_helper_rate: str = Form(""),
    special_rate_note: str = Form(""),
    db: Session = Depends(get_db),
    current_user=Depends(_require_dispatch),
):
    """The office/coordinator's first step in the driver flow: pick a
    driver, a vehicle, the hub they're dispatching from, one or more
    shipment numbers (a single truck/trip can carry multiple shipments),
    and the destination store(s) for this trip (a trip can cover
    multiple stores under one dispatch -- the driver visits each in
    turn), and (usually) the helpers riding along. The trip category
    (rate profile -- decides driver/helper pay) is derived automatically
    from the first destination store's own trip_rate_profile_id, not
    picked explicitly here. Creates the Trip in TripStatus.ASSIGNED /
    current_step "ASSIGNED"; the driver sees it on their dashboard and
    performs Checkout -> Start Trip from there."""
    special_code = _generate_special_trip_code(db) if is_special else None
    special_driver = special_helper = None
    if special_code:
        special_driver = _parse_special_rate(special_driver_rate, "driver")
        special_helper = _parse_special_rate(special_helper_rate, "helper")
        if special_driver is not None or special_helper is not None:
            _ensure_one_off_rate(db, current_user)
        if (special_driver is not None or special_helper is not None) and not (
            special_rate_note or ""
        ).strip():
            raise HTTPException(status_code=400, detail="Give a reason for the special trip rate.")
    if special_code:
        # Stands in for the shipment number(s).
        shipment_numbers = [special_code]
    else:
        try:
            shipment_numbers = [
                str(x).strip() for x in json.loads(shipment_no) if str(x).strip()
            ]
        except Exception:
            # Backward compatible with a plain single string, in case an
            # older client still sends shipment_no as one value.
            shipment_numbers = [shipment_no.strip()] if shipment_no.strip() else []

    if not shipment_numbers:
        raise HTTPException(status_code=400, detail="At least one shipment number is required.")
    bad_number = None if special_code else _invalid_shipment_number(shipment_numbers)
    if bad_number:
        raise HTTPException(
            status_code=400,
            detail=f'Shipment number "{bad_number}" must be exactly 8 digits.',
        )
    if len(shipment_numbers) != len(set(shipment_numbers)):
        raise HTTPException(status_code=400, detail="Duplicate shipment numbers entered.")
    if len(shipment_numbers) > MAX_SHIPMENT_NUMBERS:
        raise HTTPException(
            status_code=400,
            detail=f"Maximum of {MAX_SHIPMENT_NUMBERS} shipment numbers allowed.",
        )

    # No individual shipment number may already be in use on another
    # trip -- check across every trip's parsed shipment number list, not
    # just an exact match on the joined ticket_no string.
    all_used_numbers = set()
    for other_trip in db.query(Trip.ticket_no, Trip.shipment_numbers).all():
        # A trip cancelled before it started releases its shipment
        # numbers (see cancel_unstarted_trip in app/api/admin/trips.py).
        if "(cancelled #" in (other_trip.ticket_no or ""):
            continue
        if other_trip.shipment_numbers:
            try:
                all_used_numbers.update(json.loads(other_trip.shipment_numbers))
            except Exception:
                pass
        elif other_trip.ticket_no:
            all_used_numbers.add(other_trip.ticket_no)

    duplicate = next((n for n in shipment_numbers if n in all_used_numbers), None)
    if duplicate:
        raise HTTPException(
            status_code=400, detail=f'Shipment number "{duplicate}" already exists.'
        )

    shipment_no_display = ", ".join(shipment_numbers)

    try:
        helper_ids = json.loads(helper_ids)
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid helper format.")

    if len(helper_ids) != len(set(helper_ids)):
        raise HTTPException(status_code=400, detail="Duplicate helpers selected.")

    if len(helper_ids) > 3:
        raise HTTPException(status_code=400, detail="Maximum of 3 helpers allowed.")

    try:
        destination_store_ids = [int(x) for x in json.loads(destination_store_ids)]
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid destination store format.")

    if not destination_store_ids:
        raise HTTPException(
            status_code=400, detail="Select at least one destination store."
        )
    if len(destination_store_ids) != len(set(destination_store_ids)):
        raise HTTPException(status_code=400, detail="Duplicate stores selected.")
    if len(destination_store_ids) > MAX_PLANNED_STOPS:
        raise HTTPException(
            status_code=400,
            detail=f"Maximum of {MAX_PLANNED_STOPS} destination stores allowed.",
        )
    # A special trip's code isn't paired to one store (shown at every stop).
    shipment_store_map = (
        {}
        if special_code
        else _parse_shipment_stores(shipment_stores, shipment_numbers, destination_store_ids)
    )

    destination_stores = (
        db.query(Store).filter(Store.id.in_(destination_store_ids)).all()
    )
    stores_by_id = {store.id: store for store in destination_stores}
    for store_id in destination_store_ids:
        if store_id not in stores_by_id:
            raise HTTPException(
                status_code=400, detail=f"Store {store_id} not found."
            )

    primary_store = stores_by_id[destination_store_ids[0]]

    target_user = (
        db.query(User)
        .filter(User.id == driver_id, driver_user_condition())
        .first()
    )
    if not target_user:
        raise HTTPException(status_code=400, detail="Selected driver not found.")
    # Dispatcher limited to CDC / CPDC (Org Chart).
    from app.services.hub_scope import ensure_driver

    ensure_driver(db, current_user, target_user)

    # Driving, or riding along (route ride) on, a trip in progress = busy.
    if busy_on_trip(db, target_user.id):
        raise HTTPException(
            status_code=400, detail="This driver already has a trip in progress."
        )

    vehicle = (
        db.query(VehicleUnit)
        .filter(
            VehicleUnit.id == vehicle_unit_id,
            VehicleUnit.is_active.is_(True),
            VehicleUnit.is_available.is_(True),
        )
        .first()
    )
    if not vehicle:
        raise HTTPException(status_code=400, detail="Selected vehicle is unavailable.")
    # In repair = blocked; not the driver's own unit = reason required.
    unit_reason_type, unit_reason = check_unit_for_trip(
        db, target_user.id, vehicle, unit_reason_type, unit_reason_note
    )

    origin_store = db.query(Store).filter(Store.id == origin_store_id).first()
    # Any location: hub, supplier (pick-up) or customer (e.g. returns).
    if not origin_store:
        raise HTTPException(status_code=400, detail="Pick a start point.")

    # Customer Chart: the first destination's customer + tier, and the
    # trip category / lane rate that pays it (app/services/customer_tiers.py).
    plan = plan_trip(
        db,
        [stores_by_id[sid] for sid in destination_store_ids],
        origin_store,
        vehicle,
        to_ph(datetime.utcnow()).date(),
        expected_tier_id=customer_tier_id,
        allow_no_rate=bool(special_code),
    )
    trip_category = plan.profile
    if (
        special_code
        and special_driver is None
        and plan.profile is None
        and plan.lane_rule is None
        and plan.customer_rule is None
    ):
        raise HTTPException(
            status_code=400,
            detail="This location has no rate. Type the special trip rate for the driver.",
        )

    driver_employee = (
        db.query(Employee).filter(Employee.id == target_user.employee_id).first()
    )
    if not driver_employee:
        raise HTTPException(status_code=400, detail="Driver employee not found.")

    required_departments = _helper_departments_for(driver_employee.department)
    helper_objects = []
    for helper_id in helper_ids:
        helper = db.query(Employee).filter(Employee.id == helper_id).first()
        if not helper:
            raise HTTPException(status_code=404, detail=f"Helper {helper_id} not found.")
        if is_driver_as_helper(db, helper):
            # Driver as Helper: busy checks are in check_trip_crew.
            helper_objects.append(helper)
            continue
        if is_also_helper(helper):
            # Also works as helper (any department); still one trip at a time.
            if not helper.is_available:
                raise HTTPException(status_code=400, detail=f"{helper.first_name} is unavailable.")
            helper_objects.append(helper)
            continue
        if helper.position.upper() != "HELPER":
            raise HTTPException(status_code=400, detail="Invalid helper position.")
        if helper.department not in required_departments:
            raise HTTPException(status_code=400, detail="Helper department mismatch.")
        if not helper.is_available:
            raise HTTPException(
                status_code=400, detail=f"{helper.first_name} is unavailable."
            )
        helper_objects.append(helper)
    # Relief drivers: one slot per person, and not busy in the other role.
    check_trip_crew(db, target_user, helper_ids)

    try:
        new_trip = Trip(
            driver_id=target_user.id,
            origin_store_id=origin_store.id,
            vehicle_unit_id=vehicle.id,
            destination_store_id=primary_store.id,
            planned_store_ids=json.dumps(destination_store_ids),
            trip_rate_profile_id=trip_category.id if trip_category else None,
            customer_id=plan.customer_id,
            customer_tier_id=plan.tier.id if plan.tier else None,
            ticket_no=shipment_no_display,
            shipment_numbers=json.dumps(shipment_numbers),
            shipment_stores=json.dumps(shipment_store_map),
            status=TripStatus.ASSIGNED,
            current_step="ASSIGNED",
            dispatched_by_user_id=current_user.id,
            is_urgent=bool(is_urgent),
            unit_reason_type=unit_reason_type,
            unit_reason=unit_reason,
        )
        if special_driver is not None or special_helper is not None:
            new_trip.special_driver_rate = special_driver
            new_trip.special_helper_rate = special_helper
            new_trip.special_rate_note = (special_rate_note or "").strip()[:255] or None
            new_trip.special_rate_by_user_id = current_user.id
            new_trip.special_rate_at = datetime.utcnow()
        db.add(new_trip)
        db.flush()

        new_trip.trip_code = special_code or _generate_trip_code(db, new_trip.start_time)

        vehicle.is_available = False

        for helper in helper_objects:
            helper.is_available = 0
            db.add(TripHelper(trip_id=new_trip.id, helper_id=helper.id))

        # The lane's preset budget, frozen on the trip
        # (app/services/lane_budgets.py). Never blocks a dispatch.
        try:
            from app.services.lane_budgets import snapshot_for

            with db.begin_nested():
                snapshot_for(db, new_trip)
        except Exception:
            logger.exception("LANE BUDGET SNAPSHOT ERROR")

        db.commit()
    except Exception:
        logger.exception("DISPATCH TRIP ERROR")
        db.rollback()
        raise HTTPException(status_code=500, detail="Failed to dispatch trip.")

    return {
        "message": "Trip dispatched.",
        "trip_id": new_trip.id,
        "trip_code": new_trip.trip_code,
        "is_special": bool(special_code),
        "driver": target_user.username,
        "origin": origin_store.name,
        "destinations": [stores_by_id[sid].name for sid in destination_store_ids],
        "shipment_numbers": shipment_numbers,
        "shipment_no": shipment_no_display,
        "trip_category": trip_category.profile_name if trip_category else LANE_RATE_LABEL,
        "helpers_assigned": len(helper_objects),
    }


# =========================
# ONE-OFF RATE (any trip; set / change after dispatch -- even once completed)
# =========================
class SpecialRateBody(BaseModel):
    # Blank / None = not set (the category / lane rate applies).
    driver_rate: str | float | None = None
    helper_rate: str | float | None = None
    note: str = ""


def _money(value) -> str:
    return "-" if value is None else f"P{float(value):,.2f}"


@router.put("/{trip_id}/special-rate")
def set_special_rate(
    trip_id: int,
    body: SpecialRateBody,
    db: Session = Depends(get_db),
    current_user=Depends(_require_dispatch),
):
    """A one-off rate for this trip (any trip; on a special ST- trip too)
    for the driver and for each helper -- typed by the coordinator when the
    location has no rate or a different one applies. Any step, completed included, until the
    crew's payroll for that day is locked. Kept in the trip's log."""
    from app.services.payroll_lock import ensure_unlocked

    from app.services.hub_scope import ensure_trip

    _ensure_one_off_rate(db, current_user)
    ensure_trip(db, current_user, trip_id)
    trip = db.query(Trip).filter(Trip.id == trip_id).with_for_update().first()
    if not trip:
        raise HTTPException(status_code=404, detail="Trip not found.")
    if trip.status == TripStatus.CANCELLED:
        raise HTTPException(status_code=400, detail="This trip is cancelled.")

    driver_rate = _parse_special_rate(body.driver_rate, "driver")
    helper_rate = _parse_special_rate(body.helper_rate, "helper")
    note = (body.note or "").strip()[:255]
    if not note:
        raise HTTPException(status_code=400, detail="Give a reason for the rate.")

    old_driver = None if trip.special_driver_rate is None else float(trip.special_driver_rate)
    old_helper = None if trip.special_helper_rate is None else float(trip.special_helper_rate)
    if old_driver == driver_rate and old_helper == helper_rate and note == (trip.special_rate_note or ""):
        raise HTTPException(status_code=400, detail="No changes to save.")

    # Paid already? The crew's payroll for the trip day can't change.
    day = to_ph(trip.start_time or trip.created_at).date()
    from app.services.closing_period import ensure_open

    ensure_open(db, day, "this trip's rate")
    driver_employee_id = (
        db.query(User.employee_id).filter(User.id == trip.driver_id).scalar()
    )
    crew = [driver_employee_id] + [
        h for (h,) in db.query(TripHelper.helper_id).filter(TripHelper.trip_id == trip.id)
    ]
    for employee_id in crew:
        ensure_unlocked(db, employee_id, day, what="this trip's rate")

    trip.special_driver_rate = driver_rate
    trip.special_helper_rate = helper_rate
    trip.special_rate_note = note
    trip.special_rate_by_user_id = current_user.id
    trip.special_rate_at = datetime.utcnow()
    db.add(
        TripBypassLog(
            trip_id=trip.id,
            action="edit",
            performed_by_user_id=current_user.id,
            reason=(
                f"One-off rate: driver {_money(old_driver)} -> {_money(driver_rate)}, "
                f"helper {_money(old_helper)} -> {_money(helper_rate)}. {note}"
            ),
        )
    )
    db.commit()
    return {
        "message": "One-off rate saved.",
        **special_rate_info(db, trip),
    }


def special_rate_info(db: Session, trip: Trip) -> dict:
    """The special rate fields shown on a trip (Trip Dashboard view)."""
    by = db.get(User, trip.special_rate_by_user_id) if trip.special_rate_by_user_id else None
    return {
        "is_special": is_special_trip(trip),
        "special_driver_rate": (
            None if trip.special_driver_rate is None else float(trip.special_driver_rate)
        ),
        "special_helper_rate": (
            None if trip.special_helper_rate is None else float(trip.special_helper_rate)
        ),
        "special_rate_note": trip.special_rate_note,
        "special_rate_by": _person_name(by) if by else None,
        "special_rate_at": trip.special_rate_at.isoformat() if trip.special_rate_at else None,
    }


# =========================
# REORDER STOPS (driver picks their own visiting order before Checkout)
# =========================
class ReorderStopsBody(BaseModel):
    store_ids: List[int]


@router.put("/{trip_id}/reorder-stops")
def reorder_stops(
    trip_id: int,
    body: ReorderStopsBody,
    db: Session = Depends(get_db),
    current_user=Depends(get_current_user),
):
    """The coordinator picks which stores a trip covers; the driver may
    choose the order they visit them, but only before Checkout (nothing
    has been recorded against the stops yet). The set of stores must stay
    exactly the same -- only the order changes. The trip's rate profile
    (pay) stays as dispatched, even if a different store is now first."""
    trip = (
        db.query(Trip)
        .filter(
            Trip.id == trip_id,
            on_my_trip(current_user.id),
            Trip.status == TripStatus.ASSIGNED,
        )
        .with_for_update()
        .first()
    )
    if not trip:
        raise HTTPException(status_code=404, detail="Assigned trip not found.")
    if trip.current_step != "ASSIGNED":
        raise HTTPException(
            status_code=400,
            detail="The stop order can only be changed before Checkout.",
        )

    current_ids = _load_planned_store_ids(trip)
    if sorted(body.store_ids) != sorted(current_ids):
        raise HTTPException(
            status_code=400,
            detail="The reordered list must contain exactly the assigned stores.",
        )
    if body.store_ids == current_ids:
        return {"message": "Order unchanged.", "store_ids": current_ids}

    trip.planned_store_ids = json.dumps(body.store_ids)
    trip.destination_store_id = body.store_ids[0]
    db.add(
        TripBypassLog(
            trip_id=trip.id,
            action="reorder",
            performed_by_user_id=current_user.id,
            reason="Driver changed the stop order before Checkout.",
        )
    )
    db.commit()
    return {"message": "Stop order saved.", "store_ids": body.store_ids}


# =========================
# CHECKOUT (driver's first step -- upload Invoice + LM, OCR-assisted)
# =========================
@router.post("/{trip_id}/checkout")
def checkout_trip(
    trip_id: int,
    odometer_reading: int = Form(...),
    lat: float = Form(...),
    long: float = Form(...),
    invoice_photo: List[UploadFile] = File(...),
    lm_photo: List[UploadFile] = File(...),
    lm_checkout_stamped_photo: UploadFile = File(...),
    db: Session = Depends(get_db),
    current_user=Depends(get_current_user),
):
    """The driver's Checkout step -- destination store(s) were already
    picked by the coordinator at dispatch time (Trip.planned_store_ids),
    so this only records the odometer reading and the required photos:
    one or more Invoice pages, one or more plain LM (loading manifest)
    pages, and the single LM physically stamped/marked "checkout" as
    proof this step happened."""
    trip = (
        db.query(Trip)
        .filter(
            Trip.id == trip_id,
            on_my_trip(current_user.id),
            Trip.status == TripStatus.ASSIGNED,
        )
        .first()
    )
    if not trip:
        raise HTTPException(status_code=404, detail="Assigned trip not found.")

    if odometer_reading < 0:
        raise HTTPException(status_code=400, detail="Odometer reading is required.")

    if not invoice_photo or not lm_photo:
        raise HTTPException(
            status_code=400, detail="At least one Invoice and one LM photo are required."
        )

    try:
        file_service = FileService()

        for page in invoice_photo:
            invoice_url = file_service.upload_trip_checkout_invoice(
                page, trip.id, lat=lat, long=long
            )
            db.add(
                FileModel(
                    entity_type="trip",
                    entity_id=trip.id,
                    document_type="INVOICE_PHOTO",
                    file_url=invoice_url,
                    uploaded_by=current_user.id,
                )
            )

        for page in lm_photo:
            lm_url = file_service.upload_trip_checkout_lm(
                page, trip.id, lat=lat, long=long
            )
            db.add(
                FileModel(
                    entity_type="trip",
                    entity_id=trip.id,
                    document_type="LM_MANIFEST_PHOTO",
                    file_url=lm_url,
                    uploaded_by=current_user.id,
                )
            )

        lm_stamped_url = file_service.upload_trip_checkout_lm_stamped(
            lm_checkout_stamped_photo, trip.id, lat=lat, long=long
        )
        db.add(
            FileModel(
                entity_type="trip",
                entity_id=trip.id,
                document_type="LM_CHECKOUT_STAMPED_PHOTO",
                file_url=lm_stamped_url,
                uploaded_by=current_user.id,
            )
        )

        trip.odometer_reading = odometer_reading
        trip.status = TripStatus.ACTIVE
        trip.current_step = "IN_TRANSIT"
        trip.start_time = datetime.utcnow()

        db.commit()
    except Exception:
        logger.exception("CHECKOUT TRIP ERROR")
        db.rollback()
        raise HTTPException(status_code=500, detail="Failed to checkout trip.")

    return {"message": "Checked out. Trip started.", "trip_id": trip.id}


# =========================
# CHECK-IN
# =========================
class CheckInRequest(LocationRequest):
    # The store the driver says they're at (picked from the trip's
    # remaining assigned stores). Optional so older app versions, which
    # don't send it, keep the nearest-store auto-match.
    store_id: int | None = None


@router.post("/{trip_id}/check-in")
def check_in(
    trip_id: int,
    payload: CheckInRequest,
    db: Session = Depends(get_db),
    current_user=Depends(get_current_user),
):
    # ---------------------------------------
    # 1️⃣ Validate Trip Ownership & Status
    # ---------------------------------------
    # Locked so a simultaneous bypass check-in from a coordinator (which
    # locks the same row) can't both create a stop for this arrival.
    trip = (
        db.query(Trip)
        .filter(
            Trip.id == trip_id,
            on_my_trip(current_user.id),
            Trip.status == TripStatus.ACTIVE,
        )
        .with_for_update()
        .first()
    )

    if not trip:
        raise HTTPException(status_code=404, detail="Active trip not found.")

    # ---------------------------------------
    # 2️⃣ Prevent Multiple Open Stops
    # ---------------------------------------
    open_stop = (
        db.query(TripStop)
        .filter(TripStop.trip_id == trip.id, TripStop.status != StopStatus.DELIVERED)
        .first()
    )

    if open_stop:
        raise HTTPException(
            status_code=400, detail="You must check out from current stop first."
        )

    # ---------------------------------------
    # 3️⃣ Prevent Immediate Duplicate Check-In
    # ---------------------------------------
    last_stop = (
        db.query(TripStop)
        .filter(TripStop.trip_id == trip.id)
        .order_by(TripStop.id.desc())
        .first()
    )

    if last_stop and last_stop.status == StopStatus.DELIVERED:
        if last_stop.lat_out is not None and last_stop.long_out is not None:

            distance_from_last = calculate_distance_meters(
                payload.lat, payload.long, last_stop.lat_out, last_stop.long_out
            )

            if distance_from_last < 50:  # 50 meters threshold
                raise HTTPException(
                    status_code=400, detail="Already checked out from this location."
                )

    # ---------------------------------------
    # 4️⃣ Find Closest REMAINING Planned Store
    # ---------------------------------------
    # A trip's destination stores are picked by the coordinator at
    # dispatch (Trip.planned_store_ids). Match against whichever of those
    # haven't been delivered to yet, not every store in the system --
    # once every planned store is delivered, no more check-ins are
    # allowed (the driver proceeds to Checkin instead).
    planned_ids = _load_planned_store_ids(trip)
    if planned_ids:
        delivered_ids = _delivered_store_ids(db, trip.id)
        remaining_ids = [sid for sid in planned_ids if sid not in delivered_ids]
        if not remaining_ids:
            raise HTTPException(
                status_code=400,
                detail="All planned stores have been delivered. Proceed to Checkin.",
            )
        stores = db.query(Store).filter(Store.id.in_(remaining_ids)).all()
    else:
        # Legacy trips dispatched before multi-store support -- fall back
        # to matching against every store, same as before.
        remaining_ids = []
        stores = db.query(Store).all()

    outside_geofence_m = None
    if payload.store_id is not None:
        # Driver picked the store. It must be one of this trip's stores
        # not yet delivered. GPS doesn't block the arrival (signal can be
        # poor at a store), but being outside the store's radius flags the
        # stop for coordinator review.
        if payload.store_id not in remaining_ids:
            raise HTTPException(
                status_code=400,
                detail="That store isn't one of your remaining stores on this trip.",
            )
        closest_store = next(st for st in stores if st.id == payload.store_id)
        if (
            closest_store.latitude is not None
            and closest_store.longitude is not None
            and not (closest_store.latitude == 0 and closest_store.longitude == 0)
        ):
            distance = calculate_distance_meters(
                payload.lat,
                payload.long,
                closest_store.latitude,
                closest_store.longitude,
            )
            if distance > closest_store.allowed_radius_meters:
                outside_geofence_m = int(distance)
    else:
        closest_store, _ = find_nearest_store(stores, payload.lat, payload.long)

    # ---------------------------------------
    # 5️⃣ Create Trip Stop
    # ---------------------------------------
    stop = TripStop(
        trip_id=trip.id,
        store_id=closest_store.id if closest_store else None,
        status=StopStatus.CHECKED_IN,
        check_in_time=datetime.utcnow(),
        lat_in=payload.lat,
        long_in=payload.long,
        requires_review=(closest_store is None or outside_geofence_m is not None),
    )

    db.add(stop)
    db.flush()  # Get stop.id before commit

    trip.current_step = "ARRIVED"

    if outside_geofence_m is not None:
        create_notification(
            db=db,
            type_="ARRIVAL_OUTSIDE_GEOFENCE",
            driver_id=current_user.id,
            trip_id=trip.id,
            trip_stop_id=stop.id,
            message=(
                f"Driver marked arrival at {closest_store.name} but was "
                f"{outside_geofence_m} m away from the store."
            ),
        )

    # ---------------------------------------
    # 6️⃣ Notify Admin if Unknown Location
    # ---------------------------------------
    if not closest_store:
        create_notification(
            db=db,
            type_="UNREGISTERED_STORE",
            driver_id=current_user.id,
            trip_id=trip.id,
            trip_stop_id=stop.id,
            message="Driver checked in at unknown location.",
        )

    db.commit()

    return {
        "message": "Checked in successfully.",
        "store": closest_store.name if closest_store else "Unknown Location",
        "requires_review": stop.requires_review,
        "stop_id": stop.id,
    }


# =========================
# START UNLOADING
# =========================
@router.post("/{trip_id}/stops/{stop_id}/start-unloading")
def start_unloading(
    trip_id: int,
    stop_id: int,
    lat: float = Form(...),
    long: float = Form(...),
    photo: UploadFile = File(...),
    # GPS accuracy in meters, when the phone reports it.
    accuracy: float | None = Form(None),
    db: Session = Depends(get_db),
    current_user=Depends(get_current_user),
):
    trip = (
        db.query(Trip)
        .filter(
            Trip.id == trip_id,
            on_my_trip(current_user.id),
            Trip.status == TripStatus.ACTIVE,
        )
        .first()
    )
    if not trip:
        raise HTTPException(status_code=404, detail="Active trip not found.")

    stop = (
        db.query(TripStop)
        .filter(TripStop.id == stop_id, TripStop.trip_id == trip_id)
        .first()
    )
    if not stop:
        raise HTTPException(status_code=404, detail="Stop not found.")
    if stop.status != StopStatus.CHECKED_IN:
        raise HTTPException(status_code=400, detail="Must check in first.")

    stop.status = StopStatus.UNLOADING
    trip.current_step = "UNLOADING"
    # Where they unload = where the store really is.
    stop.lat_unload = lat
    stop.long_unload = long
    stop.unload_accuracy_m = accuracy
    stop.unload_at = datetime.utcnow()
    db.flush()
    try:
        from app.services.store_location import update_from_unloading

        update_from_unloading(db, stop.store)
    except Exception as exc:  # never block the driver
        logger.warning("Store location not updated from unloading: %s", exc)

    file_service = FileService()
    photo_url = file_service.upload_trip_unloading_photo(
        photo, trip_id, stop.id, lat=lat, long=long
    )

    db.add(
        FileModel(
            entity_type="trip_stop",
            entity_id=stop.id,
            document_type="UNLOADING_PHOTO",
            file_url=photo_url,
            uploaded_by=current_user.id,
        )
    )

    db.commit()

    return {"message": "Unloading started."}


# =========================
# CHECK-OUT
# =========================
@router.post("/{trip_id}/check-out/{stop_id}")
def check_out(
    trip_id: int,
    stop_id: int,
    lat: float = Form(...),
    long: float = Form(...),
    proof_photo: UploadFile = File(...),
    db: Session = Depends(get_db),
    current_user=Depends(get_current_user),
):

    stop = (
        db.query(TripStop)
        .filter(TripStop.id == stop_id, TripStop.trip_id == trip_id)
        .first()
    )

    if not stop:
        raise HTTPException(status_code=404, detail="Stop not found")

    if stop.status != StopStatus.UNLOADING:
        raise HTTPException(status_code=400, detail="Must start unloading first")

    # if lat_out and long_out not matches the lat_in and long_in, then reject the check-out
    # ---------------------------------------
    # 3️⃣ Validate CHECKOUT GPS against STORE
    # ---------------------------------------

    store = None

    # If the stop already has a store, use it.
    if stop.store_id:
        store = (
            db.query(Store)
            .filter(Store.id == stop.store_id)
            .first()
        )

    # If check-in was an unknown location,
    # try to identify the store using the CHECKOUT GPS.
    if not store:
        stores = db.query(Store).all()

        closest_store = None
        min_distance = float("inf")

        for candidate in stores:
            # Ignore stores that don't have valid coordinates yet.
            if (
                candidate.latitude is None
                or candidate.longitude is None
                or (
                    candidate.latitude == 0
                    and candidate.longitude == 0
                )
            ):
                continue

            distance = calculate_distance_meters(
                lat,
                long,
                candidate.latitude,
                candidate.longitude,
            )

            if (
                distance <= candidate.allowed_radius_meters
                and distance < min_distance
            ):
                min_distance = distance
                closest_store = candidate

        if closest_store:
            store = closest_store
            stop.store_id = closest_store.id
            stop.requires_review = False

    # No store matched -- either the driver really is somewhere
    # unregistered, or (more likely right now) stores just don't have
    # coordinates configured yet. Neither should hard-block the driver
    # from delivering: proceed without a geofence check and flag the
    # stop for office review instead, same as check-in's unregistered-
    # location handling.
    if not store:
        stop.requires_review = True

        create_notification(
            db=db,
            type_="UNREGISTERED_STORE",
            driver_id=current_user.id,
            trip_id=trip_id,
            trip_stop_id=stop.id,
            message="Driver delivered at an unregistered/unmatched location.",
        )
    else:
        # Validate checkout GPS against the store's coordinates.
        distance = calculate_distance_meters(
            lat,
            long,
            store.latitude,
            store.longitude,
        )

        if distance > store.allowed_radius_meters:
            raise HTTPException(
                status_code=400,
                detail=(
                    f"Checkout location is too far from {store.name}. "
                    f"Allowed radius is {store.allowed_radius_meters:.0f} meters."
                ),
            )

    stop.status = StopStatus.DELIVERED
    stop.check_out_time = datetime.utcnow()
    stop.lat_out = lat
    stop.long_out = long

    trip = db.query(Trip).filter(Trip.id == trip_id).first()
    if trip:
        trip.current_step = "DELIVERED"

    db.flush()

    # Upload delivery proof photo
    file_service = FileService()

    photo_url = file_service.upload_trip_pod_photo(
        proof_photo,
        trip_id=trip_id,
        stop_id=stop.id,
        geofence_label=_geofence_label(store, distance),
        lat=lat,
        long=long,
    )

    stop_file = FileModel(
        entity_type="trip_stop",
        entity_id=stop.id,
        document_type="DELIVERY_PROOF_PHOTO",
        file_url=photo_url,
        uploaded_by=current_user.id,
    )

    db.add(stop_file)

    db.commit()

    return {"message": "Delivered successfully."}


# =========================
# TRACK TRIP LOCATION
# =========================
@router.post("/{trip_id}/track")
def track_trip_location(
    trip_id: int,
    payload: TrackLocationRequest,
    request: Request,
    db: Session = Depends(get_db),
    current_user=Depends(get_current_user),

    
):
    # ---------------------------------------
    # GPS TRAFFIC SIZE
    # ---------------------------------------

    content_length = request.headers.get("content-length")

    try:
        request_bytes = int(content_length) if content_length else None
    except (TypeError, ValueError):
        request_bytes = None

    gps_traffic_logger.info(
        "trip=%s | driver=%s | request_bytes=%s | "
        "content_type=%s | lat=%s | long=%s | accuracy=%s | speed=%s",
        trip_id,
        current_user.id,
        request_bytes if request_bytes is not None else "unknown",
        request.headers.get("content-type"),
        payload.lat,
        payload.long,
        payload.accuracy,
        payload.speed,
    )


    logger.info("=" * 100)
    logger.info("TRACK REQUEST RECEIVED")
    logger.info("Trip ID        : %s", trip_id)
    logger.info("Driver ID      : %s", current_user.id)
    logger.info("Latitude       : %s", payload.lat)
    logger.info("Longitude      : %s", payload.long)
    logger.info("Accuracy       : %s", payload.accuracy)
    logger.info("Speed          : %s", payload.speed)
    logger.info("Client Time    : %s", payload.created_at)

    try:

        logger.info("Searching ACTIVE trip...")

        trip = (
            db.query(Trip)
            .filter(
                Trip.id == trip_id,
                on_my_trip(current_user.id),
                Trip.status == TripStatus.ACTIVE,
            )
            .first()
        )

        logger.info("Trip Found     : %s", "YES" if trip else "NO")

        # ---------------------------------------------------------
        # Trip not found
        # ---------------------------------------------------------
        if not trip:

            logger.warning("ACTIVE trip not found.")
            logger.info("Dumping all trips of current driver...")

            driver_trips = (
                db.query(Trip)
                .filter(Trip.driver_id == current_user.id)
                .order_by(Trip.id.desc())
                .all()
            )

            logger.info("Driver Trip Count : %s", len(driver_trips))

            if len(driver_trips) == 0:
                logger.warning("Driver has NO trips.")
            else:
                for t in driver_trips:
                    logger.info(
                        "[Trip] id=%s | status=%s | start=%s | end=%s",
                        t.id,
                        t.status,
                        t.start_time,
                        t.end_time,
                    )

            logger.error("TRACK REQUEST REJECTED")
            logger.info("=" * 100)

            raise HTTPException(
                status_code=404,
                detail="Active trip not found.",
            )

        # ---------------------------------------------------------
        # Save GPS Log
        # ---------------------------------------------------------

        logger.info("Creating GPSLog object...")

        gps_log = GPSLog(
            trip_id=trip.id,
            trip_stop_id=None,
            action_type=GPSActionType.TRACK,
            actual_lat=payload.lat,
            actual_long=payload.long,
            accuracy=payload.accuracy,
            speed=payload.speed,
            created_at=payload.created_at or datetime.utcnow(),
        )

        db.add(gps_log)

        logger.info("Committing GPS log...")

        db.commit()

        logger.info("Commit successful.")

        logger.info("GPS Log ID     : %s", gps_log.id)
        logger.info("Trip ID        : %s", gps_log.trip_id)

        logger.info("TRACK REQUEST COMPLETED")
        logger.info("=" * 100)

        return {"message": "Tracking saved"}

    except HTTPException:
        raise

    except Exception:
        logger.exception("TRACK ENDPOINT CRASHED")

        try:
            db.rollback()
        except Exception:
            pass

        raise


class TrackBatchRequest(BaseModel):
    points: list[TrackLocationRequest]


# Most points one batch request may carry (the app sends 200 at a time).
TRACK_BATCH_MAX = 500


# =========================
# TRACK TRIP LOCATION -- BATCH (offline queue upload)
# =========================
@router.post("/{trip_id}/track/batch")
def track_trip_location_batch(
    trip_id: int,
    payload: TrackBatchRequest,
    db: Session = Depends(get_db),
    current_user=Depends(get_current_user),
):
    """GPS points saved on the phone while offline, many per request, so a
    long queue (thousands of points) uploads in a few requests instead of
    one round trip per point. Same rules as /track: only to the driver's
    own ACTIVE trip."""
    points = payload.points or []
    if len(points) > TRACK_BATCH_MAX:
        raise HTTPException(
            status_code=400,
            detail=f"At most {TRACK_BATCH_MAX} points per batch.",
        )
    trip = (
        db.query(Trip)
        .filter(
            Trip.id == trip_id,
            on_my_trip(current_user.id),
            Trip.status == TripStatus.ACTIVE,
        )
        .first()
    )
    if not trip:
        raise HTTPException(status_code=404, detail="Active trip not found.")
    now = datetime.utcnow()
    db.add_all(
        [
            GPSLog(
                trip_id=trip.id,
                trip_stop_id=None,
                action_type=GPSActionType.TRACK,
                actual_lat=p.lat,
                actual_long=p.long,
                accuracy=p.accuracy,
                speed=p.speed,
                created_at=p.created_at or now,
            )
            for p in points
        ]
    )
    db.commit()
    gps_traffic_logger.info(
        "trip=%s | driver=%s | batch=%s points", trip_id, current_user.id, len(points)
    )
    return {"message": "Tracking saved", "saved": len(points)}


# =========================
# CHECKIN (final step -- back at hub, closes the trip)
# =========================
@router.post("/{trip_id}/checkin")
def checkin_trip(
    trip_id: int,
    lat: float = Form(...),
    long: float = Form(...),
    stamped_invoice_photo: UploadFile = File(...),
    db: Session = Depends(get_db),
    current_user=Depends(get_current_user),
):
    # ---------------------------------------
    # 1️⃣ Validate Trip Ownership & Status
    # ---------------------------------------
    trip = (
        db.query(Trip)
        .filter(
            Trip.id == trip_id,
            on_my_trip(current_user.id),
            Trip.status == TripStatus.ACTIVE,
        )
        .first()
    )

    if not trip:
        raise HTTPException(status_code=404, detail="Active trip not found.")

    if trip.current_step != "DELIVERED":
        raise HTTPException(
            status_code=400, detail="Complete delivery at your current stop first."
        )

    # ---------------------------------------
    # 2️⃣ Prevent Completion If Stop Still Open
    # ---------------------------------------
    # A driver may Checkin even with planned stores still remaining
    # undelivered (e.g. a store was closed or the plan changed) -- they
    # just can't have a stop currently open (checked-in/unloading but not
    # yet marked delivered).
    open_stop = (
        db.query(TripStop)
        .filter(TripStop.trip_id == trip.id, TripStop.status != StopStatus.DELIVERED)
        .first()
    )

    if open_stop:
        raise HTTPException(
            status_code=400,
            detail="You must be delivered at your current stop before checking in.",
        )

    # ---------------------------------------
    # 3️⃣ Validate GPS Against Allowed Hub Locations
    # ---------------------------------------
    # A trip can only be checked in once the driver's GPS is back within
    # range of a hub (Store.is_hub) -- each hub's own latitude/longitude/
    # allowed_radius_meters (from tpc_stores) defines its geofence.
    hub_stores = db.query(Store).filter(Store.is_hub.is_(True)).all()

    if not hub_stores:
        raise HTTPException(
            status_code=500, detail="Hub locations not configured in system."
        )

    valid_hub, min_distance = find_nearest_store(hub_stores, lat, long, hub_only=True)

    if not valid_hub:
        hub_names = ", ".join(store.name for store in hub_stores)
        raise HTTPException(
            status_code=400,
            detail=f"You must return to one of: {hub_names} to check in.",
        )

    # ---------------------------------------
    # 4️⃣ Complete Trip
    # ---------------------------------------

    completion_time = datetime.utcnow()

    trip.status = TripStatus.PENDING_APPROVAL
    trip.current_step = "CHECKIN"
    trip.end_time = completion_time

    completion_log = GPSLog(
        trip_id=trip.id,
        trip_stop_id=None,
        action_type=GPSActionType.TRACK,
        # action_type=GPSActionType.COMPLETED,
        actual_lat=lat,
        actual_long=long,
        created_at=completion_time,
    )

    db.add(completion_log)

    for trip_helper in trip.trip_helpers:
        trip_helper.helper.is_available = 1

    if trip.vehicle_unit:
        trip.vehicle_unit.is_available = True

    db.flush()

    # ---------------------------------------
    # 5️⃣ Upload stamped invoice photo
    #
    # TODO: same as check_out -- confirm the actual FileService method
    # name against your real service class.
    # ---------------------------------------
    file_service = FileService()

    photo_url = file_service.upload_trip_end_photo(
        stamped_invoice_photo,
        trip.id,
        geofence_label=_geofence_label(valid_hub, min_distance),
        lat=lat,
        long=long,
    )

    trip_file = FileModel(
        entity_type="trip",
        entity_id=trip.id,
        document_type="STAMPED_INVOICE_PHOTO",
        file_url=photo_url,
        uploaded_by=current_user.id,
    )

    db.add(trip_file)

    # ---------------------------------------
    # 6️⃣ Notify Admin
    # ---------------------------------------
    create_notification(
        db=db,
        type_="TRIP_COMPLETED",
        driver_id=current_user.id,
        trip_id=trip.id,
        message=f"Trip completed at {valid_hub.name} and awaiting admin approval.",
    )

    db.commit()

    return {"message": "Trip submitted for approval.", "completed_at": valid_hub.name}

# =========================
# TRIP HELPERS
# =========================
@router.post("/{trip_id}/helpers")
def add_helpers_to_trip(
    trip_id: int,
    payload: AddHelperRequest,
    db: Session = Depends(get_db),
    current_user=Depends(get_current_user),
):
    # ---------------------------------------
    # 1️⃣ Validate Trip
    # ---------------------------------------
    trip = (
        db.query(Trip)
        .filter(
            Trip.id == trip_id,
            Trip.driver_id == current_user.id,
            Trip.status == TripStatus.ACTIVE,
        )
        .first()
    )

    if not trip:
        raise HTTPException(status_code=404, detail="Active trip not found.")

    # ---------------------------------------
    # 2️⃣ Validate Max 3 Helpers
    # ---------------------------------------
    if len(payload.helper_ids) == 0:
        raise HTTPException(status_code=400, detail="No helpers selected.")

    if len(payload.helper_ids) > 3:
        raise HTTPException(status_code=400, detail="Maximum of 3 helpers allowed.")

    # ---------------------------------------
    # 3️⃣ Prevent Duplicate Assignment
    # ---------------------------------------
    existing_count = db.query(TripHelper).filter(TripHelper.trip_id == trip.id).count()

    if existing_count + len(payload.helper_ids) > 3:
        raise HTTPException(status_code=400, detail="Trip already has maximum helpers.")

    # ---------------------------------------
    # 4️⃣ Determine Allowed Helper Department
    # ---------------------------------------
    driver_employee = (
        db.query(Employee).filter(Employee.id == current_user.employee_id).first()
    )

    if not driver_employee:
        raise HTTPException(status_code=400, detail="Driver employee record not found.")

    if driver_employee.department == "CpdcDriver":
        required_department = "CpdcHelper"
    elif driver_employee.department == "CdcDriver":
        required_department = "CdcHelper"
    else:
        raise HTTPException(
            status_code=400,
            detail="Driver department is not eligible for helper assignment.",
        )

    # ---------------------------------------
    # 5️⃣ Validate Each Helper
    # ---------------------------------------
    for helper_id in payload.helper_ids:

        helper = db.query(Employee).filter(Employee.id == helper_id).first()

        if not helper:
            raise HTTPException(
                status_code=404, detail=f"Helper ID {helper_id} not found."
            )

        if helper.position.upper() != "HELPER":
            raise HTTPException(
                status_code=400, detail=f"{helper.first_name} is not a helper."
            )

        if helper.department != required_department:
            raise HTTPException(
                status_code=400,
                detail=f"{helper.first_name} does not belong to required department.",
            )

        if not helper.is_available:
            raise HTTPException(
                status_code=400, detail=f"{helper.first_name} is currently unavailable."
            )

        # Lock helper
        helper.is_available = 0

        # Create mapping
        trip_helper = TripHelper(trip_id=trip.id, helper_id=helper.id)

        db.add(trip_helper)

    db.commit()

    return {"message": "Helpers assigned successfully."}


# =========================
# DRIVER TRIP SUMMARY
# =========================
@router.get("/trip-summary")
def driver_trip_summary(
    db: Session = Depends(get_db), current_user=Depends(get_current_user)
):

    # Get PH current time
    now_ph = datetime.utcnow() + timedelta(hours=8)

    # PH start and end of day
    today_start_ph = datetime.combine(now_ph.date(), datetime.min.time())
    today_end_ph = datetime.combine(now_ph.date(), datetime.max.time())

    # Convert PH day → UTC for DB comparison
    today_start_utc = today_start_ph - timedelta(hours=8)
    today_end_utc = today_end_ph - timedelta(hours=8)

    base_query = db.query(Trip).filter(Trip.driver_id == current_user.id)

    active_count = base_query.filter(Trip.status == TripStatus.ACTIVE).count()

    # Being checked: waiting for the coordinator, Office or Finance.
    pending_count = base_query.filter(
        Trip.status.in_([
            TripStatus.PENDING_MANUAL_APPROVAL,
            TripStatus.PENDING_APPROVAL,
            TripStatus.PENDING_OFFICE_REVIEW,
            TripStatus.PENDING_FINANCE_REVIEW,
        ])
    ).count()

    completed_today_count = base_query.filter(
        Trip.status == TripStatus.COMPLETED,
        Trip.end_time >= today_start_utc,
        Trip.end_time <= today_end_utc,
    ).count()

    total_completed_count = base_query.filter(
        Trip.status == TripStatus.COMPLETED
    ).count()

    # This pay cutoff: how many were the 1st trip of their day and how
    # many were succeeding trips (they're paid differently).
    first_trips, succeeding_trips, cutoff_label = _cutoff_trip_order(db, current_user, now_ph.date())

    return {
        "active_trips": active_count,
        "pending_trips": pending_count,
        "completed_today": completed_today_count,
        "total_completed": total_completed_count,
        "first_trips": first_trips,
        "succeeding_trips": succeeding_trips,
        "cutoff_label": cutoff_label,
    }


def _cutoff_trip_order(db: Session, user, today) -> tuple[int, int, str | None]:
    from app.api.admin.trips import _trip_of_day
    from app.models.employees import Employee
    from app.services.payroll_cutoffs import employee_cutoff

    employee = db.get(Employee, user.employee_id) if user.employee_id else None
    if employee is None:
        return 0, 0, None
    start, end = employee_cutoff(db, employee, today)
    start_utc = datetime.combine(start, datetime.min.time()) - timedelta(hours=8)
    end_utc = datetime.combine(end, datetime.min.time()) + timedelta(days=1) - timedelta(hours=8)
    trips = (
        db.query(Trip)
        .filter(
            Trip.driver_id == user.id,
            Trip.status != TripStatus.CANCELLED,
            Trip.is_archived.is_(False),
            Trip.start_time >= start_utc,
            Trip.start_time < end_utc,
        )
        .all()
    )
    nth = _trip_of_day(db, trips)
    first = sum(1 for t in trips if nth.get(t.id) == 1)
    label = f"{start.strftime('%b %d')} - {end.strftime('%b %d')}"
    return first, len(trips) - first, label


# =========================
# GET DRIVER TRIPS LIST
# =========================
@router.get("/my-trips")
def get_my_trips(
    cutoff: str | None = Query(None),
    # Or a PH date range ("YYYY-MM-DD", either end optional) -- web
    # driver Trips page's Custom dates (app/services/trip_date_filter.py).
    date_from: str | None = Query(None),
    date_to: str | None = Query(None),
    db: Session = Depends(get_db),
    current_user=Depends(get_current_user),
):
    query = db.query(Trip).options(
        joinedload(Trip.stops).joinedload(TripStop.store)
    ).filter(
        on_my_trip(current_user.id),
        Trip.status != TripStatus.PENDING_MANUAL_APPROVAL,
    )

    if cutoff:
        try:
            cursor_key = parse_cutoff_value(cutoff)
        except ValueError:
            raise HTTPException(status_code=400, detail="Invalid cutoff format.")

        # Same period_bounds() the wallet uses, and the same field
        # (start_time) the cutoff list itself is anchored on -- keeps
        # "which trips fall in period X" consistent everywhere.
        start_utc, end_utc, _, _ = period_bounds(cursor_key)

        query = query.filter(
            Trip.start_time >= start_utc,
            Trip.start_time <= end_utc,
        )
    elif date_from or date_to:
        from app.services.trip_date_filter import filter_trip_dates

        query = filter_trip_dates(query, None, date_from, date_to)

    trips = query.order_by(Trip.start_time.desc()).all()

    results = []
    helpers_by_trip = trip_helpers(db, [t.id for t in trips])
    # 1st / 2nd... trip of that PH day for the driver (same count as Trip
    # Approvals: by start time, cancelled / archived trips skipped).
    from app.api.admin.trips import _trip_of_day

    nth_of_day = _trip_of_day(
        db,
        [t for t in trips if t.driver_id == current_user.id and t.status != TripStatus.CANCELLED],
    )

    for trip in trips:
        # Delivery stores, in stop order, de-duplicated (a trip can have
        # multiple stops at the same store).
        ordered_stops = sorted(
            trip.stops, key=lambda s: s.check_in_time or datetime.min
        )
        stores = []
        for stop in ordered_stops:
            if stop.store and stop.store.name not in stores:
                stores.append(stop.store.name)

        results.append(
            {
                "id": trip.id,
                "ticket_no": trip.ticket_no,
                "trip_code": trip.trip_code,
                "vehicle": (trip.vehicle_unit.unit_code if trip.vehicle_unit else None),
                "trip_profile": (
                    trip.trip_rate_profile.profile_name
                    if trip.trip_rate_profile
                    else None
                ),
                "status": (
                    trip.status.value if hasattr(trip.status, "value") else trip.status
                ),
                "start_time": trip.start_time,
                "end_time": trip.end_time,
                "stores": stores,
                "my_role": my_role(trip, current_user.id),
                # Helpers on this trip (Trips tab -> Trip Details).
                "helpers": helpers_by_trip.get(trip.id, []),
                # 1 = first trip of the day, 2+ = succeeding (driver only).
                "trip_of_day": nth_of_day.get(trip.id),
            }
        )

    return api_response(results)


# =========================
# GET SINGLE TRIP (driver's own trip detail / review screen)
# =========================
# NOTE: nested under /trip-detail/ (not a bare "/{trip_id}") so this can't
# collide with any other single-segment GET route already registered on
# this router.
@router.get("/trip-detail/{trip_id}")
def get_trip_detail(
    trip_id: int,
    db: Session = Depends(get_db),
    current_user=Depends(get_current_user),
):
    trip = (
        db.query(Trip)
        .options(joinedload(Trip.stops).joinedload(TripStop.store))
        .filter(Trip.id == trip_id, on_my_trip(current_user.id))
        .first()
    )

    if not trip:
        raise HTTPException(status_code=404, detail="Trip not found.")

    ordered_stops = sorted(
        trip.stops, key=lambda s: s.check_in_time or datetime.min
    )
    stores = []
    for stop in ordered_stops:
        if stop.store and stop.store.name not in stores:
            stores.append(stop.store.name)

    return api_response(
        {
            "id": trip.id,
            "ticket_no": trip.ticket_no,
            "trip_code": trip.trip_code,
            "vehicle": (trip.vehicle_unit.unit_code if trip.vehicle_unit else None),
            "trip_profile": (
                trip.trip_rate_profile.profile_name
                if trip.trip_rate_profile
                else None
            ),
            "status": (
                trip.status.value if hasattr(trip.status, "value") else trip.status
            ),
            "start_time": trip.start_time,
            "end_time": trip.end_time,
            "stores": stores,
        }
    )
@router.get("/profile")
def get_driver_profile(
    db: Session = Depends(get_db),
    current_user=Depends(get_current_user),
):
    # 1️⃣ Get employee record
    employee = (
        db.query(Employee).filter(Employee.id == current_user.employee_id).first()
    )

    if not employee:
        raise HTTPException(status_code=404, detail="Employee profile not found.")

    # 2️⃣ Build full name
    full_name = f"{employee.first_name} {employee.last_name}"

    # 3️⃣ Return combined data
    return {
        "user_id": current_user.id,
        "username": current_user.username,
        "role": current_user.role,
        "employee_id": employee.id,
        "full_name": full_name,
        "first_name": employee.first_name,
        "last_name": employee.last_name,
        "department": employee.department,
        "position": employee.position,
        "email": employee.email,
    }

    # wallet
# =========================
# WALLET - SETTLEMENT DATE SOURCE
# =========================
# A trip only counts toward the driver's wallet once its
# TripFinanceReview has been fully approved. Which date within that
# review workflow determines the payroll cutoff is controlled by a
# single switch, so it can be changed later without touching the query
# logic below.
#
#   "coordinator" -> TripFinanceReview.coordinator_settlement_date
#   "office"      -> TripFinanceReview.office_reviewed_at
#   "finance"     -> TripFinanceReview.approved_at
#
# This used to be a hardcoded WALLET_SETTLEMENT_SOURCE = "coordinator"
# constant. It now lives in the tpc_app_settings table (key
# "wallet_settlement_source") so it can be changed by updating a row
# instead of editing code and redeploying -- see get_wallet_settlement_source()
# below, and app/models/app_setting.py for the table itself.
WALLET_SETTLEMENT_SOURCE_DEFAULT = "coordinator"

WALLET_SETTLEMENT_ATTR = {
    "coordinator": "coordinator_settlement_date",
    "office": "office_reviewed_at",
    "finance": "approved_at",
}


def get_wallet_settlement_source(db: Session) -> str:
    """Reads the `wallet_settlement_source` row from tpc_app_settings.

    Required by: get_wallet() and get_wallet_cutoffs() below, which both
    need to know which TripFinanceReview date column decides whether a
    trip's earnings fall inside the payroll cutoff being viewed.

    Falls back to WALLET_SETTLEMENT_SOURCE_DEFAULT if the setting row is
    missing (e.g. a fresh database before the seed migration has run) or
    holds a value outside WALLET_SETTLEMENT_ATTR, so a missing/bad setting
    degrades to the previous hardcoded behavior instead of crashing.
    """
    setting = (
        db.query(AppSetting)
        .filter(AppSetting.key == "wallet_settlement_source")
        .first()
    )

    if setting and setting.value in WALLET_SETTLEMENT_ATTR:
        return setting.value

    return WALLET_SETTLEMENT_SOURCE_DEFAULT


def _wallet_settlement_column(source: str):
    """SQLAlchemy column to filter/order by, for the given settlement source."""
    return getattr(TripFinanceReview, WALLET_SETTLEMENT_ATTR[source])


def _driver_trip_rate(trip, idx: int, rules, first=None, carry_rows=()) -> float | None:
    """Driver pay for one trip: first or next trip of the day, with the
    truck type / lane / effective date rules applied. None when the trip
    has no category and no rule pays it. `first` = that day's first trip:
    if its category carries its next rate (e.g. KA), a succeeding trip
    pays the rate set for its category after that first one (carry_rows,
    Trip Categories), else the first category's next rate -- unless it has
    its own one-off rate."""
    rates = resolve_trip_rates(
        trip, to_ph(trip.start_time or trip.created_at).date(), rules
    )
    rate = rates["driver_first_trip_rate" if idx == 0 else "driver_next_trip_rate"]
    if (
        idx > 0
        and first is not None
        and first.trip_rate_profile is not None
        and first.trip_rate_profile.carry_next_rate
        and first.special_driver_rate is None
        and trip.special_driver_rate is None
    ):
        first_day = to_ph(first.start_time or first.created_at).date()
        first_rates = resolve_trip_rates(first, first_day, rules)
        set_for = carry_rates_for(first.trip_rate_profile_id, first_day, carry_rows, first_rates)
        rate = (set_for.get(trip.trip_rate_profile_id) or first_rates)["driver_next_trip_rate"]
    if not trip.trip_rate_profile and not rate:
        return None
    return rate


def _wallet_settlement_value(review: TripFinanceReview, source: str):
    """Actual datetime value on a loaded review, for the given settlement source."""
    return getattr(review, WALLET_SETTLEMENT_ATTR[source])


# =========================
# WALLET - AVAILABLE CUTOFFS
# =========================
@router.get("/wallet/cutoffs")
def get_wallet_cutoffs(
    db: Session = Depends(get_db),
    current_user=Depends(get_current_user),
):
    # NOTE: this list of selectable periods is intentionally independent
    # of finance-review approval status. It anchors on the driver's very
    # first trip so past periods stay visible/browsable for tracking
    # purposes even before they've been approved -- the *earnings shown
    # inside* a given period (see get_wallet below) are still gated on
    # an approved TripFinanceReview and its settlement date.
    settlement_source = get_wallet_settlement_source(db)

    log_wallet_event(
        "wallet_cutoffs_request",
        driver_id=current_user.id,
        settlement_source=settlement_source,
        settlement_attr=WALLET_SETTLEMENT_ATTR[settlement_source],
    )

    first_trip = (
        db.query(Trip)
        .filter(Trip.driver_id == current_user.id)
        .order_by(Trip.start_time.asc())
        .first()
    )

    current_key = period_key(now_ph())

    if not first_trip:
        _, _, value, label = period_bounds(current_key)
        log_wallet_event(
            "wallet_cutoffs_result",
            driver_id=current_user.id,
            first_trip_found=False,
            cutoffs=[{"value": value, "label": label}],
        )
        return api_response([{"value": value, "label": label}])

    cursor_key = period_key(to_ph(first_trip.start_time))  # UTC -> PH before keying

    log_wallet_event(
        "wallet_cutoffs_first_trip",
        driver_id=current_user.id,
        trip_id=first_trip.id,
        trip_start_time_raw=first_trip.start_time,
        trip_start_time_ph=to_ph(first_trip.start_time),
    )

    cutoffs = []
    for _ in range(500):
        _, _, value, label = period_bounds(cursor_key)
        cutoffs.append({"value": value, "label": label})

        if cursor_key >= current_key:
            break

        cursor_key = next_period_key(cursor_key)

    cutoffs.reverse()

    log_wallet_event(
        "wallet_cutoffs_result",
        driver_id=current_user.id,
        first_trip_found=True,
        cutoff_count=len(cutoffs),
        cutoffs=cutoffs,
    )

    return api_response(cutoffs)


@router.get("/wallet")
def get_wallet(
    cutoff: str | None = Query(None),
    db: Session = Depends(get_db),
    current_user=Depends(get_current_user),
):
    if cutoff:
        try:
            cursor_key = parse_cutoff_value(cutoff)
        except ValueError:
            raise HTTPException(status_code=400, detail="Invalid cutoff format.")
    else:
        cursor_key = period_key(now_ph())

    start_utc, end_utc, cutoff_value, label = period_bounds(cursor_key)

    settlement_source = get_wallet_settlement_source(db)
    settlement_col = _wallet_settlement_column(settlement_source)

    log_wallet_event(
        "wallet_request",
        driver_id=current_user.id,
        cutoff_param=cutoff,
        settlement_source=settlement_source,
        settlement_attr=WALLET_SETTLEMENT_ATTR[settlement_source],
        cutoff_value=cutoff_value,
        cutoff_label=label,
        start_utc=start_utc,
        end_utc=end_utc,
    )

    trip_reviews = (
        db.query(Trip, TripFinanceReview)
        .join(TripFinanceReview, TripFinanceReview.trip_id == Trip.id)
        .filter(
            Trip.driver_id == current_user.id,
            TripFinanceReview.status == FinanceReviewStatus.APPROVED,
            settlement_col >= start_utc,
            settlement_col <= end_utc,
        )
        .order_by(settlement_col.asc())
        .all()
    )

    log_wallet_event(
        "wallet_matched_reviews",
        driver_id=current_user.id,
        count=len(trip_reviews),
        reviews=[
            {
                "trip_id": trip.id,
                "ticket_no": trip.ticket_no,
                "review_id": review.id,
                "review_status": review.status.value,
                "settlement_date_raw": _wallet_settlement_value(review, settlement_source),
                "settlement_date_ph": to_ph(
                    _wallet_settlement_value(review, settlement_source)
                ),
                "has_rate_profile": trip.trip_rate_profile is not None,
            }
            for trip, review in trip_reviews
        ],
    )

    trips_by_day: dict[str, list[tuple[Trip, TripFinanceReview]]] = {}
    for trip, review in trip_reviews:
        settlement_date = _wallet_settlement_value(review, settlement_source)
        day_key = to_ph(settlement_date).strftime("%Y-%m-%d")  # group by settlement date's PH day
        trips_by_day.setdefault(day_key, []).append((trip, review))

    total_earnings = 0.0
    raw_transactions = []
    rate_rules = load_rules(db)
    carry_rows = load_carry_rates(db)

    for day_key, day_items in trips_by_day.items():
        day_items.sort(key=lambda item: (item[0].start_time or item[0].created_at, item[0].id))
        for idx, (trip, review) in enumerate(day_items):
            rate = _driver_trip_rate(trip, idx, rate_rules, first=day_items[0][0], carry_rows=carry_rows)
            if rate is None:
                continue
            total_earnings += rate

            raw_transactions.append({
                "id": str(trip.id),
                "shipment": f"Shipment #{trip.ticket_no}",
                "trip_label": f"Trip #{idx + 1}",
                "start_time": trip.start_time,
                "end_time": trip.end_time,
                "sort_time": _wallet_settlement_value(review, settlement_source),
                "amount": rate,
                "cutoff": cutoff_value,
            })

    raw_transactions.sort(key=lambda t: t["sort_time"], reverse=True)

    transactions = [
        {
            "id": t["id"],
            "shipment": t["shipment"],
            "trip": t["trip_label"],
            "start_time": to_ph(t["start_time"]).strftime("%b %d • %I:%M %p"),
            "end_time": to_ph(t["end_time"]).strftime("%b %d • %I:%M %p"),
            "amount": t["amount"],
            "cutoff": t["cutoff"],
        }
        for t in raw_transactions
    ]

    # =========================
    # EXPECTED PAYMENT
    # =========================
    # `earnings` above only counts trips whose finance review has been
    # fully APPROVED and settled within this cutoff -- so a driver who
    # completed trips in this period sees ₱0 until office/finance review
    # catches up. `expected_earnings` is a separate, independent estimate:
    # every trip that *started* in this cutoff, rated the same way
    # (first-trip-of-day vs next-trip-of-day), regardless of review
    # status. It intentionally is not reconciled against `earnings` --
    # the two use different day-groupings (settlement day vs trip day) --
    # it's purely "what this driver can expect for trips in this period".
    expected_trips_qs = (
        db.query(Trip)
        .filter(
            Trip.driver_id == current_user.id,
            Trip.start_time >= start_utc,
            Trip.start_time <= end_utc,
        )
        .order_by(Trip.start_time.asc())
        .all()
    )

    expected_by_day: dict[str, list[Trip]] = {}
    for trip in expected_trips_qs:
        day_key = to_ph(trip.start_time).strftime("%Y-%m-%d")
        expected_by_day.setdefault(day_key, []).append(trip)

    expected_earnings = 0.0
    expected_carry_rows = load_carry_rates(db)
    for day_items in expected_by_day.values():
        for idx, trip in enumerate(day_items):
            rate = _driver_trip_rate(trip, idx, rate_rules, first=day_items[0], carry_rows=expected_carry_rows)
            if rate is None:
                continue
            expected_earnings += rate

    log_wallet_event(
        "wallet_response",
        driver_id=current_user.id,
        cutoff_value=cutoff_value,
        cutoff_label=label,
        earnings=round(total_earnings, 2),
        trips=len(trip_reviews),
        expected_earnings=round(expected_earnings, 2),
        expected_trips=len(expected_trips_qs),
        transactions=transactions,
    )

    return api_response({
        "cutoff_value": cutoff_value,
        "cutoff_label": label,
        "earnings": round(total_earnings, 2),
        "trips": len(trip_reviews),
        "expected_earnings": round(expected_earnings, 2),
        "expected_trips": len(expected_trips_qs),
        "transactions": transactions,
    })

# =========================
# DRIVER SELF-DISPATCH (app/services/self_dispatch.py)
#
# Before the daily cut-off (e.g. 06:00 PH) a driver fills in their own
# Trip Dispatch: shipment numbers (each with its store) and helpers. Their
# name, assigned unit and origin (CPDC -> Coca Cola Cebu Plant, CDC ->
# Consolacion DC) are filled in. It goes through dispatch_trip, so every
# dispatch rule applies (shipment numbers, busy driver, unit, helpers).
# =========================
def _self_name(user) -> str:
    from app.utils.user_display import display_name

    return display_name(user) or user.username


def _self_dispatch_unit(db: Session, user):
    """(unit, problem) -- their assigned unit, if it can go out now."""
    from app.services.fleet_status import unit_statuses
    from app.services.vehicle_assignment import assigned_unit_of

    unit = assigned_unit_of(db, user.id)
    if unit is None:
        return None, "No unit is assigned to you. Ask your coordinator to dispatch your trip."
    if not unit.is_active:
        return unit, "Your assigned unit is inactive. Ask your coordinator to dispatch your trip."
    status = unit_statuses(db, [unit]).get(unit.id) or {}
    if status.get("status") in ("breakdown", "maintenance", "hold", "retired"):
        return unit, (
            f"Your unit is on {status.get('status_label', 'hold').lower()}. "
            "Ask your coordinator to dispatch your trip in another unit."
        )
    if not unit.is_available:
        return unit, "Your unit is already on a trip."
    return unit, None


@router.get("/self-dispatch")
def self_dispatch_info(
    db: Session = Depends(get_db),
    current_user=Depends(get_current_user),
):
    """What the driver's own Trip Dispatch form needs: is it open now, and
    the filled-in driver / unit / origin (with what blocks it, if any)."""
    from app.services import self_dispatch as sd

    employee = db.get(Employee, current_user.employee_id) if current_user.employee_id else None
    unit, unit_problem = _self_dispatch_unit(db, current_user)
    origin = sd.origin_for(db, employee.department if employee else None)
    busy = busy_on_trip(db, current_user.id)
    window = sd.window(db)
    problem = None
    if busy:
        problem = "You already have a trip in progress."
    elif unit_problem:
        problem = unit_problem
    elif origin is None:
        problem = "Your origin hub isn't set up. Ask your coordinator to dispatch your trip."
    return {
        "window": window,
        "can_edit_settings": sd.can_edit_settings(db, current_user),
        "driver": {
            "id": current_user.id,
            "name": _self_name(current_user),
            "department": employee.department if employee else None,
        },
        "unit": (
            {
                "id": unit.id,
                "plate_number": unit.plate_number,
                "unit_code": unit.unit_code,
                "truck_type": unit.truck_type.name if unit.truck_type else None,
            }
            if unit
            else None
        ),
        "origin": {"id": origin.id, "name": origin.name} if origin else None,
        "problem": problem,
        "can_dispatch": window["open"] and problem is None,
    }


class SelfDispatchShipment(BaseModel):
    number: str
    store_ids: List[int]


class SelfDispatchIn(BaseModel):
    # Destination stores in visiting order.
    store_ids: List[int]
    shipments: List[SelfDispatchShipment]
    helper_ids: List[int] = []


@router.post("/self-dispatch")
def self_dispatch(
    payload: SelfDispatchIn,
    db: Session = Depends(get_db),
    current_user=Depends(get_current_user),
):
    from app.services import self_dispatch as sd

    window = sd.window(db)
    if not window["open"]:
        raise HTTPException(status_code=403, detail=window["message"])
    info = self_dispatch_info(db=db, current_user=current_user)
    if info["problem"]:
        raise HTTPException(status_code=400, detail=info["problem"])
    numbers = [s.number.strip() for s in payload.shipments if s.number.strip()]
    result = dispatch_trip(
        driver_id=current_user.id,
        vehicle_unit_id=info["unit"]["id"],
        origin_store_id=info["origin"]["id"],
        destination_store_ids=json.dumps(payload.store_ids),
        customer_tier_id=None,
        shipment_no=json.dumps(numbers),
        shipment_stores=json.dumps(
            {s.number.strip(): s.store_ids for s in payload.shipments if s.number.strip()}
        ),
        helper_ids=json.dumps(payload.helper_ids),
        unit_reason_type="",
        unit_reason_note="",
        is_urgent=False,
        is_special=False,
        db=db,
        current_user=current_user,
    )
    return {**result, "message": "Trip dispatched. Check it on your Home screen to start."}


class SelfDispatchSettingsIn(BaseModel):
    enabled: bool = True
    until: str  # "HH:MM", Philippine time


@router.get("/self-dispatch/settings")
def get_self_dispatch_settings(
    db: Session = Depends(get_db),
    current_user=Depends(get_current_user),
):
    from app.services import self_dispatch as sd

    return {**sd.window(db), "can_edit": sd.can_edit_settings(db, current_user)}


@router.put("/self-dispatch/settings")
def set_self_dispatch_settings(
    payload: SelfDispatchSettingsIn,
    db: Session = Depends(get_db),
    current_user=Depends(get_current_user),
):
    """Superadmin, or anyone ticked Trip Dispatch -> Driver self-dispatch
    time on the Org Chart: the daily cut-off (e.g. move 06:00 to 08:00
    when the coordinator isn't in yet)."""
    from app.services import self_dispatch as sd

    if not sd.can_edit_settings(db, current_user):
        raise HTTPException(
            status_code=403,
            detail="Only superadmin or someone with Trip Dispatch -> Driver self-dispatch time can change this.",
        )
    try:
        sd.save(db, payload.enabled, payload.until, _self_name(current_user))
    except ValueError:
        raise HTTPException(status_code=400, detail="Enter the time as HH:MM, e.g. 06:00.")
    return {**sd.window(db), "can_edit": True}
