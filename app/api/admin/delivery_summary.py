# app/api/admin/delivery_summary.py
#
# Delivery Summary -- the monthly Coca-Cola delivery report (the "Tytan
# Prime Coca-Cola Delivery Summary" spreadsheet), built from the trips
# instead of typed by hand:
#   * Total Trips Summary: trips per driver and truck type, per location
#     (origin) and truck type, and per day.
#   * "<truck type> Records": one row per driver per day -- origin,
#     plate, category, helpers, Yes / Absent / LEAVE, first dispatch time,
#     last return time and the number of trips that day.
# Counts every started trip in the month that wasn't cancelled.

from collections import Counter, defaultdict
from datetime import date, datetime, timedelta

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy.orm import Session, joinedload

from app.core.database import get_db
from app.core.dependencies import require_role_or_module
from app.models.attendance import AttendanceRecord
from app.models.employees import Employee
from app.models.stores import Store
from app.models.truck_type import TruckType
from app.models.trip_helper import TripHelper
from app.models.trips import Trip, TripStatus
from app.models.user import User, UserRole
from app.models.vehicle_unit import VehicleUnit
from app.services.hub_scope import allowed_trip_groups, in_groups, scope_trips
from app.utils.user_display import display_name
from app.services.user_roles import driver_employee_ids, helper_name

router = APIRouter(prefix="/admin/delivery-summary", tags=["Delivery Summary"])

_require_access = require_role_or_module(
    roles=["admin", "coordinator_admin", "coordinator"],
    module_key="trip_management.delivery_summary",
)

PH = timedelta(hours=8)
NO_TRUCK_TYPE = "No vehicle type"


def _month_bounds(month: str) -> tuple[date, date]:
    try:
        first = datetime.strptime(month, "%Y-%m").date()
    except ValueError:
        raise HTTPException(status_code=400, detail="Month must look like 2026-06.")
    nxt = date(first.year + (first.month == 12), first.month % 12 + 1, 1)
    return first, nxt - timedelta(days=1)


def _hhmm(dt: datetime | None) -> str | None:
    return (dt + PH).strftime("%I:%M %p").lstrip("0") if dt else None


# Longest range one summary covers (every day is listed).
MAX_RANGE_DAYS = 93


# Daily table (Total Trips Summary -> DAILY): one column per origin hub
# for the 6W / other trucks, and one for every 10wwv trip (any hub).
HUB_SHORT = {
    "coca cola cebu plant": "CPDC",
    "coca cola consolacion dc": "CDC",
    # Same place as Consolacion DC -- counted together.
    "tytan - consolacion yard": "CDC",
}
HUB_TITLE = {"CPDC": "Coca Cola Cebu Plant", "CDC": "Coca Cola Consolacion DC + Tytan - Consolacion Yard"}
TEN_WHEELER = "10WV"


def _is_ten_wheeler(truck: str | None) -> bool:
    return bool(truck) and truck.replace(" ", "").lower().startswith("10w")


def _fmt_ph(dt: datetime | None) -> str | None:
    return (dt + PH).strftime("%b %d, %Y %I:%M %p").replace(" 0", " ") if dt else None


def _daily_table(db: Session, trips, first: date, last: date) -> dict:
    """{columns: [{key, label, title}], rows: [{date, counts, total}],
    trips: {date: {key: [trip...]}}} -- the eye icon lists a cell's trips
    with when they were dispatched and when the driver checked out in the
    app."""
    from app.services.trip_source import trip_sources

    sources = trip_sources(db, [t.id for t in trips])
    hub_names = [h.name for h in db.query(Store).filter(Store.is_hub.is_(True)).order_by(Store.name)]
    cells: dict[str, dict[str, list]] = defaultdict(lambda: defaultdict(list))
    used: set[str] = set()
    titles: dict[str, str] = {}
    for trip in trips:
        vehicle = trip.vehicle_unit
        truck = vehicle.truck_type.name if vehicle and vehicle.truck_type else NO_TRUCK_TYPE
        origin = trip.origin_store.name if trip.origin_store else "Unknown"
        if _is_ten_wheeler(truck):
            key = TEN_WHEELER
            titles[key] = "Every 10-wheeler trip (any hub)"
        else:
            key = HUB_SHORT.get(origin.lower().strip(), origin)
            titles[key] = HUB_TITLE.get(key, origin)
        used.add(key)
        src = sources.get(trip.id, {})
        by_app = src.get("source") == "app" or (
            src.get("source") == "bypass" and "Checkout" not in src.get("bypassed_steps", [])
        )
        # The day it was dispatched (same date the trip list shows).
        day = str(((trip.created_at or trip.start_time) + PH).date())
        cells[day][key].append(
            {
                "trip_id": trip.id,
                "trip_code": trip.trip_code,
                "shipment": trip.ticket_no,
                "driver": display_name(trip.driver) if trip.driver else None,
                "plate": (vehicle.plate_number or vehicle.unit_code) if vehicle else None,
                "truck_type": truck,
                "origin": origin,
                "status": getattr(trip.status, "value", trip.status),
                "dispatched_at": _fmt_ph(trip.created_at),
                # Checkout done by the driver on the phone; else how it came in.
                "checked_out_at": _fmt_ph(trip.start_time) if by_app else None,
                "checkout_by": "app" if by_app else (
                    "manual" if src.get("source") == "manual" else "office"
                ),
            }
        )
    # CPDC, CDC first, other hubs, 10WV last; the usual three always shown.
    fixed = ["CPDC", "CDC"]
    for name in hub_names:
        short = HUB_SHORT.get(name.lower().strip())
        if short:
            titles.setdefault(short, HUB_TITLE.get(short, name))
    others = sorted(used - set(fixed) - {TEN_WHEELER})
    keys = [k for k in fixed if k in titles or k in used] + others + [TEN_WHEELER]
    titles.setdefault(TEN_WHEELER, "Every 10-wheeler trip (any hub)")
    # Trips in the range dispatched earlier (e.g. Sat for a Mon trip) get
    # their own rows before the first day, so every trip is counted once.
    earliest = min([first] + [date.fromisoformat(d) for d in cells])
    rows = []
    for i in range((last - earliest).days + 1):
        d = str(earliest + timedelta(days=i))
        counts = {k: len(cells[d].get(k, [])) for k in keys}
        rows.append({"date": d, "counts": counts, "total": sum(counts.values())})
    return {
        "columns": [{"key": k, "label": k, "title": titles.get(k, k)} for k in keys],
        "rows": rows,
        "trips": {d: dict(v) for d, v in cells.items()},
    }


def _range_bounds(date_from: str, date_to: str) -> tuple[date, date]:
    try:
        first = datetime.strptime(date_from, "%Y-%m-%d").date()
        last = datetime.strptime(date_to, "%Y-%m-%d").date()
    except ValueError:
        raise HTTPException(status_code=400, detail="Dates must look like 2026-10-01.")
    if last < first:
        raise HTTPException(status_code=400, detail="Date to is before date from.")
    if (last - first).days + 1 > MAX_RANGE_DAYS:
        raise HTTPException(
            status_code=400,
            detail=f"Pick a range of up to {MAX_RANGE_DAYS} days.",
        )
    return first, last


@router.get("")
def get_delivery_summary(
    date_from: str | None = Query(None, description="YYYY-MM-DD"),
    date_to: str | None = Query(None, description="YYYY-MM-DD"),
    # Older callers: a whole month.
    month: str | None = Query(None, description="YYYY-MM"),
    db: Session = Depends(get_db),
    current_user: User = Depends(_require_access),
):
    if date_from and date_to:
        first, last = _range_bounds(date_from, date_to)
    elif month:
        first, last = _month_bounds(month)
    else:
        raise HTTPException(status_code=400, detail="Pick a date range.")
    driver_ids = driver_employee_ids(db)  # Driver as Helper tag
    start_utc = datetime.combine(first, datetime.min.time()) - PH
    end_utc = datetime.combine(last + timedelta(days=1), datetime.min.time()) - PH

    allowed = allowed_trip_groups(db, current_user)  # CDC / CPDC only
    trips = (
        scope_trips(db.query(Trip), allowed)
        .options(
            joinedload(Trip.driver).joinedload(User.employee),
            joinedload(Trip.vehicle_unit).joinedload(VehicleUnit.truck_type),
            joinedload(Trip.origin_store),
            joinedload(Trip.trip_rate_profile),
            joinedload(Trip.trip_helpers).joinedload(TripHelper.helper),
        )
        .filter(
            Trip.start_time.isnot(None),
            Trip.start_time >= start_utc,
            Trip.start_time < end_utc,
            Trip.status != TripStatus.CANCELLED,
        )
        .order_by(Trip.start_time.asc())
        .all()
    )

    # Only active employees -- an inactive employee (or disabled account)
    # is left out of every list and total.
    def _active(user) -> bool:
        return bool(
            user
            and user.is_active
            and (user.employee is None or user.employee.is_active == 1)
        )

    trips = [trip for trip in trips if _active(trip.driver)]

    # ---- one record per driver, per day, per truck actually used (a
    # driver who switched trucks that day has a row on each truck's tab)
    days: dict[tuple, dict] = {}
    driver_trucks: dict[int, Counter] = defaultdict(Counter)
    for trip in trips:
        day = (trip.start_time + PH).date()
        vehicle = trip.vehicle_unit
        truck = (
            vehicle.truck_type.name
            if vehicle and vehicle.truck_type
            else NO_TRUCK_TYPE
        )
        driver_trucks[trip.driver_id][truck] += 1
        row = days.setdefault(
            (day, trip.driver_id, truck),
            {
                "date": str(day),
                "driver_id": trip.driver_id,
                "driver": display_name(trip.driver) if trip.driver else None,
                "origin": trip.origin_store.name if trip.origin_store else None,
                "plate": (vehicle.plate_number or vehicle.unit_code) if vehicle else None,
                "truck_type": truck,
                "categories": [],
                "helpers": [],
                "status": "Yes",
                "first_time": _hhmm(trip.start_time),
                "last_time": None,
                "trips": 0,
                "_last_end": None,
            },
        )
        row["trips"] += 1
        profile = trip.trip_rate_profile
        category = (profile.code or profile.profile_name) if profile else None
        if category and category not in row["categories"]:
            row["categories"].append(category)
        for th in trip.trip_helpers:
            if th.helper:
                name = helper_name(th.helper, driver_ids)
                if name not in row["helpers"]:
                    row["helpers"].append(name)
        if trip.end_time and (row["_last_end"] is None or trip.end_time > row["_last_end"]):
            row["_last_end"] = trip.end_time
            row["last_time"] = _hhmm(trip.end_time)

    # ---- driver-days with no trip but Absent / On Leave (the sheet lists them)
    drivers = {
        u.id: u
        for u in db.query(User).options(joinedload(User.employee)).filter(User.id.in_(driver_trucks.keys() or [0]))
    }
    by_employee = {u.employee_id: u for u in drivers.values() if u.employee_id}
    if by_employee:
        for rec in db.query(AttendanceRecord).filter(
            AttendanceRecord.employee_id.in_(by_employee.keys()),
            AttendanceRecord.attendance_date >= first,
            AttendanceRecord.attendance_date <= last,
            AttendanceRecord.status.in_(["Absent", "On Leave"]),
        ):
            user = by_employee[rec.employee_id]
            if any(k[0] == rec.attendance_date and k[1] == user.id for k in days):
                continue
            usual_truck = driver_trucks[user.id].most_common(1)[0][0]
            days[(rec.attendance_date, user.id, usual_truck)] = {
                "date": str(rec.attendance_date),
                "driver_id": user.id,
                "driver": display_name(user),
                "origin": None,
                "plate": None,
                # Their usual truck this month, so they land on its tab.
                "truck_type": usual_truck,
                "categories": [],
                "helpers": [],
                "status": "LEAVE" if rec.status == "On Leave" else "Absent",
                "first_time": None,
                "last_time": None,
                "trips": 0,
                "_last_end": None,
            }

    per_driver_day: dict[tuple, list] = defaultdict(list)
    for (day, driver_id, truck), row in days.items():
        if row["trips"]:
            per_driver_day[(day, driver_id)].append((truck, row["trips"]))
    for (day, driver_id, truck), row in days.items():
        row["other_trucks"] = [
            {"truck_type": t, "trips": n}
            for t, n in per_driver_day[(day, driver_id)]
            if t != truck
        ]

    records: dict[str, list] = defaultdict(list)
    for row in sorted(days.values(), key=lambda r: (r["date"], r["first_time"] or "~", r["driver"] or "")):
        row.pop("_last_end", None)
        records[row["truck_type"]].append(row)

    # ---- summaries (the sheet lists every driver / location / day, 0s too)
    per_driver = Counter()
    per_location = Counter()
    per_day = Counter()
    per_day_location = defaultdict(set)
    for trip in trips:
        vehicle = trip.vehicle_unit
        truck = vehicle.truck_type.name if vehicle and vehicle.truck_type else NO_TRUCK_TYPE
        per_driver[(trip.driver_id, truck)] += 1
        origin = trip.origin_store.name if trip.origin_store else "Unknown"
        per_location[(origin, truck)] += 1
        day = str((trip.start_time + PH).date())
        per_day[day] += 1
        per_day_location[day].add(origin)

    truck_types = [
        t.name
        for t in db.query(TruckType)
        .filter(TruckType.is_active.is_(True))
        .order_by(TruckType.name.asc())
    ]
    for t in records:
        if t not in truck_types:
            truck_types.append(t)

    # Every active driver: under this month's truck(s), else the truck of
    # their latest trip, else "No truck type".
    all_drivers = [
        user
        for user in db.query(User)
        .options(joinedload(User.employee))
        .filter(User.role == UserRole.DRIVER, User.is_active.is_(True))
        .all()
        if _active(user) and in_groups(user.employee, allowed)
    ]
    latest_truck = {}
    for driver_id, truck_name in (
        db.query(Trip.driver_id, TruckType.name)
        .join(VehicleUnit, VehicleUnit.id == Trip.vehicle_unit_id)
        .join(TruckType, TruckType.id == VehicleUnit.truck_type_id)
        .filter(Trip.start_time.isnot(None))
        .order_by(Trip.start_time.asc())
    ):
        latest_truck[driver_id] = truck_name
    driver_rows = []
    seen = set()
    for (driver_id, truck), n in per_driver.items():
        seen.add(driver_id)
        user = drivers.get(driver_id) or db.get(User, driver_id)
        driver_rows.append(
            {
                "driver_id": driver_id,
                "driver": display_name(user) if user else "Unknown",
                "truck_type": truck,
                "trips": n,
            }
        )
    for user in all_drivers:
        if user.id not in seen:
            driver_rows.append(
                {
                    "driver_id": user.id,
                    "driver": display_name(user),
                    "truck_type": latest_truck.get(user.id, NO_TRUCK_TYPE),
                    "trips": 0,
                }
            )
    if any(r["truck_type"] == NO_TRUCK_TYPE for r in driver_rows) and NO_TRUCK_TYPE not in truck_types:
        truck_types.append(NO_TRUCK_TYPE)
    order = {t: i for i, t in enumerate(truck_types)}
    driver_rows.sort(key=lambda r: (order.get(r["truck_type"], 99), -r["trips"], r["driver"] or ""))

    # Every hub x truck type (0 when nothing went out).
    hubs = [h.name for h in db.query(Store).filter(Store.is_hub.is_(True)).order_by(Store.name)]
    location_names = hubs + sorted({loc for loc, _ in per_location} - set(hubs))
    location_rows = [
        {"location": loc, "truck_type": t, "trips": per_location.get((loc, t), 0)}
        for t in truck_types
        for loc in location_names
        if per_location.get((loc, t), 0) or t != NO_TRUCK_TYPE
    ]

    untyped = Counter()
    for trip in trips:
        vehicle = trip.vehicle_unit
        if not (vehicle and vehicle.truck_type):
            label = (vehicle.unit_code or vehicle.plate_number) if vehicle else "No vehicle"
            untyped[(vehicle.id if vehicle else None, label)] += 1

    all_days = [str(first + timedelta(days=i)) for i in range((last - first).days + 1)]
    hub_label = " + ".join(hubs) if hubs else ""

    return {
        "month": month,
        "date_from": str(first),
        "date_to": str(last),
        "total_trips": len(trips),
        "truck_types": truck_types,
        "by_driver": driver_rows,
        "by_location": location_rows,
        "by_day": [
            {
                "date": d,
                "location": " + ".join(sorted(per_day_location[d])) if per_day_location[d] else hub_label,
                "trips": per_day.get(d, 0),
            }
            for d in all_days
        ],
        "daily_table": _daily_table(db, trips, first, last),
        "records": {t: records.get(t, []) for t in truck_types},
        # Trips on vehicles without a truck type (set it in Fleet).
        "no_truck_type": [
            {"vehicle_id": vid, "vehicle": label, "trips": n}
            for (vid, label), n in sorted(untyped.items(), key=lambda x: -x[1])
        ],
    }


# ---------------------------------------------------------------------------
# Daily Summary tab: every trip dispatched on one day (PH date), with its
# origin hub, truck type and outlets. Type of Truck / Origin Hub filters
# and previous / next day are on the page; the lists for the filters come
# back here (every active truck type and hub, so they don't change as you
# move between days).
# ---------------------------------------------------------------------------
_TRIP_STATE = {
    TripStatus.ASSIGNED: "Assigned",
    TripStatus.ACTIVE: "On trip",
}


@router.get("/daily")
def get_daily_summary(
    day: str = Query(..., description="YYYY-MM-DD"),
    # Optional last day (the Excel export's Daily Summary sheet covers the
    # whole range picked); one day when left out.
    day_to: str | None = Query(None, description="YYYY-MM-DD"),
    db: Session = Depends(get_db),
    current_user: User = Depends(_require_access),
):
    from sqlalchemy import func

    from app.api.office.trips import _STATUS_BY_KEY, document_status, trip_outlet_names
    from app.services.trip_rates import category_label

    driver_ids = driver_employee_ids(db)  # Driver as Helper tag

    if day_to:
        the_day, last_day = _range_bounds(day, day_to)
    else:
        try:
            the_day = last_day = datetime.strptime(day, "%Y-%m-%d").date()
        except ValueError:
            raise HTTPException(status_code=400, detail="Date must look like 2026-11-24.")
    start_utc = datetime.combine(the_day, datetime.min.time()) - PH
    end_utc = datetime.combine(last_day + timedelta(days=1), datetime.min.time()) - PH
    when = func.coalesce(Trip.start_time, Trip.created_at)

    trips = (
        scope_trips(db.query(Trip), allowed_trip_groups(db, current_user))
        .options(
            joinedload(Trip.driver).joinedload(User.employee),
            joinedload(Trip.vehicle_unit).joinedload(VehicleUnit.truck_type),
            joinedload(Trip.origin_store),
            joinedload(Trip.finance_review),
            joinedload(Trip.trip_rate_profile),
            joinedload(Trip.trip_helpers).joinedload(TripHelper.helper),
        )
        .filter(
            Trip.is_archived.is_(False),
            Trip.status != TripStatus.CANCELLED,
            when >= start_utc,
            when < end_utc,
        )
        .order_by(when.asc(), Trip.id.asc())
        .all()
    )
    outlets = trip_outlet_names(db, trips)
    now = datetime.utcnow()

    rows = []
    for trip in trips:
        vehicle = trip.vehicle_unit
        key, _ = document_status(trip, trip.finance_review, now)
        status = _TRIP_STATE.get(trip.status) or (_STATUS_BY_KEY.get(key) or {}).get("label") or "-"
        rows.append(
            {
                "trip_id": trip.id,
                "trip_code": trip.trip_code,
                "shipment": trip.ticket_no,
                "date": str(((trip.start_time or trip.created_at) + PH).date()),
                "trip_category": category_label(trip),
                "time": _hhmm(trip.start_time or trip.created_at),
                "end_time": _hhmm(trip.end_time),
                "driver": display_name(trip.driver) if trip.driver else None,
                "helpers": [
                    helper_name(th.helper, driver_ids)
                    for th in trip.trip_helpers
                    if th.helper
                ],
                "plate": (vehicle.plate_number or vehicle.unit_code) if vehicle else None,
                "truck_type": vehicle.truck_type.name if vehicle and vehicle.truck_type else NO_TRUCK_TYPE,
                "origin": trip.origin_store.name if trip.origin_store else None,
                "outlets": outlets.get(trip.id, []),
                "status": status,
            }
        )

    truck_types = [
        t.name for t in db.query(TruckType).filter(TruckType.is_active.is_(True)).order_by(TruckType.name.asc())
    ]
    if any(r["truck_type"] == NO_TRUCK_TYPE for r in rows):
        truck_types.append(NO_TRUCK_TYPE)
    hubs = [h.name for h in db.query(Store).filter(Store.is_hub.is_(True)).order_by(Store.name)]
    for r in rows:
        if r["origin"] and r["origin"] not in hubs:
            hubs.append(r["origin"])

    return {
        "date": str(the_day),
        "date_to": str(last_day),
        "total_trips": len(rows),
        "truck_types": truck_types,
        "hubs": hubs,
        "trips": rows,
    }
