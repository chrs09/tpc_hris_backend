# app/api/admin/trips.py

from app.services.payroll_lock import ensure_trip_unlocked
from app.models.gps_log import GPSLog
from app.models.trip_models import GPSActionType
from app.schemas import trip
from fastapi import (
    APIRouter,
    Depends,
    HTTPException,
    Body,
    Form,
    UploadFile,
    File as FastAPIFile,
    Query,
)
from sqlalchemy import func, or_
from sqlalchemy.orm import Session, joinedload
from datetime import datetime, timedelta

from app.core.database import get_db
from app.core.dependencies import get_current_trip_manager, get_current_user, require_role_or_module, require_superadmin
from app.models.trips import Trip, TripStatus
from app.models.notification import Notification
from app.models.trip_stops import TripStop, StopStatus
from app.models.user import User, UserRole
from app.models.employees import Employee
from app.models.trip_helper import TripHelper
from app.models.trip_bypass_log import TripBypassLog
from app.services.trip_source import trip_helpers, trip_sources
from app.models.trip_remark import TripRemark
from app.models.trip_finance_review import FinanceReviewStatus, TripFinanceReview
from app.models.files import File
from app.models.stores import Store
from app.services.file_service import FileService
from app.services.trip_remarks import (
    serialize_bypass_remarks,
    serialize_trip_remarks,
)
from app.utils.timezone import ph_to_utc, utc_to_ph
from app.services.customer_tiers import apply_plan, plan_trip
from app.services.trip_rates import category_label
from app.services.user_roles import (
    can_be_helper,
    check_trip_crew,
    driver_employee_ids,
    driver_user_condition,
    helper_name,
    is_also_helper,
    is_driver_as_helper,
    is_relief_driver,
    out_as_helper,
)
from app.utils.user_display import display_name as _display_name
from app.services.approval_chain import immediate_head, trips_for_me
from app.models.route_ride import RouteRide
from app.services.route_ride import riders_of
from app.api.driver.trips import (
    _load_planned_store_ids,
    _delivered_store_ids,
    _load_shipment_numbers,
    _load_shipment_stores,
    _parse_shipment_stores,
    shipments_for_store,
    _invalid_shipment_number,
    _helper_departments_for,
    is_special_trip,
    special_rate_info,
    _can_dispatch,
    can_set_one_off_rate,
    MAX_PLANNED_STOPS,
    MAX_SHIPMENT_NUMBERS,
)
from app.models.vehicle_unit import VehicleUnit
from app.services.trip_date_filter import filter_trip_dates
from app.services.hub_scope import (
    allowed_trip_groups,
    ensure_driver,
    groups_label,
    guard_trip_scope,
    in_groups,
    pick_trip_group,
    scope_trips,
    visible_trip_groups,
    visible_trip_ids,
)

# Trip Dashboard: an assigned trip not checked out this long after dispatch
# is overdue.
OVERDUE_HOURS = 24
from app.models.truck_type import TruckType
from app.models.TripRate import TripRateProfile
from app.services.vehicle_assignment import check_unit_for_trip, trip_unit_flags
from pydantic import BaseModel
import json
import re

router = APIRouter(
    prefix="/admin/trips", tags=["Admin Trips"], dependencies=[Depends(guard_trip_scope)]
)


# Human-readable label for each Trip.current_step value -- shown on the
# Trip Dashboard's Active Trips list so a coordinator can see exactly
# which driver-triggered step a trip is on right now (e.g. the driver
# tapping "Checkout" on their phone moves current_step straight to
# IN_TRANSIT, since Checkout now starts the trip in one action -- see
# checkout_trip() in app/api/driver/trips.py). RETURNING is a legacy
# fallback for trips stuck there from before "Back to Source" was
# removed.
CURRENT_STEP_LABELS = {
    "ASSIGNED": "Assigned (Not Started)",
    "IN_TRANSIT": "Checked Out (In Transit)",
    "ARRIVED": "Arrived at Store",
    "UNLOADING": "Unloading",
    "DELIVERED": "Delivered",
    "RETURNING": "Returning to Hub",
    "CHECKIN": "Checked In (At Hub)",
}


def _current_step_label(current_step: str | None) -> str:
    return CURRENT_STEP_LABELS.get(current_step, current_step or "-")


def _current_stop_name(db: Session, trip: Trip) -> str | None:
    """Best-effort "where is this trip right now" label: the open stop's
    store while ARRIVED/UNLOADING, the last delivered store while
    DELIVERED, or the next undelivered planned store otherwise (e.g.
    IN_TRANSIT, heading there)."""
    if trip.current_step in ("ARRIVED", "UNLOADING"):
        open_stop = (
            db.query(TripStop)
            .filter(
                TripStop.trip_id == trip.id,
                TripStop.status != StopStatus.DELIVERED,
            )
            .order_by(TripStop.id.desc())
            .first()
        )
        if open_stop and open_stop.store:
            return open_stop.store.name

    planned_ids = _load_planned_store_ids(trip)
    if not planned_ids:
        return None

    delivered_ids = _delivered_store_ids(db, trip.id)

    if trip.current_step == "DELIVERED":
        last_delivered = (
            db.query(TripStop)
            .filter(
                TripStop.trip_id == trip.id,
                TripStop.status == StopStatus.DELIVERED,
            )
            .order_by(TripStop.id.desc())
            .first()
        )
        if last_delivered and last_delivered.store:
            return last_delivered.store.name

    remaining_ids = [sid for sid in planned_ids if sid not in delivered_ids]
    if remaining_ids:
        next_store = db.query(Store).filter(Store.id == remaining_ids[0]).first()
        if next_store:
            return next_store.name

    return None


# =========================
# SUMMARY
# =========================
# Trips recorded on the Trip Manual Entries page (logged there with this
# action -- see app/api/admin/trip_manual_entries.py), so lists can badge
# them apart from trips done on the driver's phone.
def _manual_entry_trip_ids(db: Session, trip_ids) -> set:
    if not trip_ids:
        return set()
    return {
        row[0]
        for row in db.query(TripBypassLog.trip_id)
        .filter(
            TripBypassLog.trip_id.in_(list(trip_ids)),
            TripBypassLog.action == "manual-entry",
        )
        .all()
    }


# Which trip of the driver's day each trip is (1 = first, 2 = second ...),
# by PH trip date and start time -- the same rule as payroll's 1st / 2nd
# and the Trip column on Trip Documents (was dispatch time, which
# disagreed for manual entries encoded later, trips dispatched the night
# before and moved dates). Cancelled / archived trips don't count.
def _trip_of_day(db: Session, trips) -> dict:
    trips = [t for t in trips if (t.start_time or t.created_at)]
    if not trips:
        return {}
    days = {utc_to_ph(t.start_time or t.created_at).date() for t in trips}
    start = ph_to_utc(datetime.combine(min(days), datetime.min.time()))
    end = ph_to_utc(datetime.combine(max(days), datetime.min.time())) + timedelta(days=1)
    when = func.coalesce(Trip.start_time, Trip.created_at)
    rows = (
        db.query(Trip.id, Trip.driver_id, when)
        .filter(
            Trip.driver_id.in_({t.driver_id for t in trips}),
            when >= start,
            when < end,
            Trip.status != TripStatus.CANCELLED,
            Trip.is_archived.is_(False),
        )
        .order_by(when, Trip.id)
        .all()
    )
    seen = {}
    nth = {}
    for trip_id, driver_id, at in rows:
        key = (driver_id, utc_to_ph(at).date())
        seen[key] = seen.get(key, 0) + 1
        nth[trip_id] = seen[key]
    return nth


@router.get("/summary")
def get_trip_summary(
    # "dashboard": the Trip Dashboard's cards. The person's CDC / CPDC
    # limit (Org Chart) applies either way.
    scope: str | None = Query(None),
    # Trip Dashboard's CDC / CPDC filter (within the person's own limit).
    trip_group: str | None = Query(None),
    db: Session = Depends(get_db), current_admin=Depends(require_role_or_module(roles=["admin", "superadmin", "coordinator_admin", "coordinator"], module_key=["trip_management.trips", "trip_management.trip_dashboard"]))
):
    own_hubs = allowed_trip_groups(db, current_admin)
    hubs = pick_trip_group(own_hubs, trip_group)

    def trips_q():
        return scope_trips(db.query(Trip), hubs)

    # Today in PH, as the UTC range the timestamp columns are stored in.
    ph_today = utc_to_ph(datetime.utcnow()).date()
    day_start = ph_to_utc(datetime.combine(ph_today, datetime.min.time()))
    day_end = day_start + timedelta(days=1)

    # Trips dispatched today; a driver's 2nd, 3rd ... of the day are the
    # ones past their first.
    dispatched_today = trips_q().filter(
        Trip.created_at >= day_start,
        Trip.created_at < day_end,
        Trip.status != TripStatus.CANCELLED,
        Trip.is_archived.is_(False),
    )
    trips_today = dispatched_today.count()
    drivers_today = dispatched_today.with_entities(
        func.count(func.distinct(Trip.driver_id))
    ).scalar() or 0

    return {
        "assigned_trips": trips_q()
        .filter(Trip.status == TripStatus.ASSIGNED)
        .count(),
        "pending_trips": trips_q()
        .filter(
            Trip.status.in_(
                [TripStatus.PENDING_APPROVAL, TripStatus.PENDING_MANUAL_APPROVAL]
            ),
            Trip.is_archived.is_(False),
        )
        .count(),
        "active_trips": trips_q().filter(Trip.status == TripStatus.ACTIVE).count(),
        # Active trips that started (checked out) today, PH time.
        "active_today": trips_q()
        .filter(
            Trip.status == TripStatus.ACTIVE,
            Trip.start_time >= day_start,
            Trip.start_time < day_end,
        )
        .count(),
        # Checked in (back at the hub) today: fully approved trips, plus
        # trips dispatched today whose check-in is still going through
        # approvals.
        "completed_today": trips_q()
        .filter(
            Trip.end_time >= day_start,
            Trip.end_time < day_end,
            Trip.status != TripStatus.CANCELLED,
            Trip.is_archived.is_(False),
            or_(
                Trip.status == TripStatus.COMPLETED,
                Trip.created_at >= day_start,
            ),
        )
        .count(),
        "succeeding_trips_today": trips_today - drivers_today,
        # Assigned trips still not checked out OVERDUE_HOURS after dispatch
        # (the rest of assigned_trips are on time).
        "assigned_overdue": trips_q()
        .filter(
            Trip.status == TripStatus.ASSIGNED,
            Trip.created_at < datetime.utcnow() - timedelta(hours=OVERDUE_HOURS),
        )
        .count(),
        "overdue_hours": OVERDUE_HOURS,
        # CDC / CPDC filter: only offered when this person sees both.
        "trip_groups": visible_trip_groups(own_hubs),
        # Truck type filter on the dashboard (10wwv, 6W Dropside, ...).
        "truck_types": [
            {"id": t.id, "name": t.name}
            for t in db.query(TruckType).order_by(TruckType.name.asc()).all()
        ],
    }


# =========================
# GET AVAILABLE DRIVERS
#
# Drivers a trip manager can start a trip for (see the driver_id bypass
# on POST /driver/trips/start) -- active accounts with no trip already
# in progress.
# =========================
@router.get("/available-drivers")
def get_available_drivers(
    db: Session = Depends(get_db), current_admin=Depends(require_role_or_module(roles=["admin", "superadmin", "coordinator_admin", "coordinator"], module_key=["trip_management.trips", "trip_management.trip_assignment", "trip_management.trip_dashboard"]))
):
    drivers_with_active_trip = {
        row[0]
        for row in db.query(Trip.driver_id)
        .filter(Trip.status == TripStatus.ACTIVE)
        .all()
    }
    # Riding along (route ride) on an active trip = busy too.
    drivers_with_active_trip |= {
        row[0]
        for row in db.query(RouteRide.rider_user_id)
        .join(Trip, Trip.id == RouteRide.trip_id)
        .filter(Trip.status == TripStatus.ACTIVE)
        .all()
    }

    drivers = (
        db.query(User)
        .options(joinedload(User.employee))
        .filter(driver_user_condition(), User.is_active.is_(True))
        .order_by(User.username.asc())
        .all()
    )
    # Only the CDC / CPDC drivers this person works with (Org Chart).
    allowed = allowed_trip_groups(db, current_admin)
    drivers = [d for d in drivers if in_groups(d.employee, allowed)]
    out_helpers = out_as_helper(db, [d.employee_id for d in drivers if d.employee_id])
    # Driver Monitoring: on hold or on approved leave today.
    from app.services.driver_availability import blocked_ids

    blocked = blocked_ids(db, [d.employee_id for d in drivers if d.employee_id])

    return [
        {
            "id": driver.id,
            "username": driver.username,
            "employee_id": driver.employee_id,
            "employee_name": (
                f"{driver.employee.first_name} {driver.employee.last_name}"
                if driver.employee
                else None
            ),
            # A helper picked to drive (relief driver): dispatch's "Helper as Driver" list.
            "is_relief_driver": is_relief_driver(driver),
            "position": driver.employee.position if driver.employee else None,
        }
        for driver in drivers
        if driver.id not in drivers_with_active_trip
        # A relief driver out on a trip as a helper is busy too.
        and not (is_relief_driver(driver) and not driver.employee.is_available)
        # ...and so is a driver out on a trip as a helper (Driver as Helper).
        and driver.employee_id not in out_helpers
        and driver.employee_id not in blocked
    ]


# =========================
# GET PENDING
# =========================
@router.get("/pending")
def get_pending_trips(
    cutoff: str | None = Query(None),
    date_from: str | None = Query(None),
    date_to: str | None = Query(None),
    db: Session = Depends(get_db), current_admin=Depends(require_role_or_module(roles=["admin", "superadmin", "coordinator_admin"], module_key="trip_management.trips"))
):
    query = (
        scope_trips(db.query(Trip), allowed_trip_groups(db, current_admin))
        .options(joinedload(Trip.driver))
        .filter(
            # PENDING_MANUAL_APPROVAL: a coordinator_admin's manual entry
            # still waiting for a superadmin -- listed here too so it
            # isn't only visible on the Trip Manual Entries page.
            Trip.status.in_(
                [TripStatus.PENDING_APPROVAL, TripStatus.PENDING_MANUAL_APPROVAL]
            ),
            Trip.is_archived.is_(False),
        )
    )
    trips = (
        filter_trip_dates(query, cutoff, date_from, date_to)
        .order_by(Trip.start_time.desc())
        .all()
    )
    manual_ids = _manual_entry_trip_ids(db, [trip.id for trip in trips])
    # "For me": the head on the driver's Org Chart chain -- a manual entry
    # awaiting a superadmin is the superadmin's.
    for_me_ids = trips_for_me(
        db,
        [trip for trip in trips if trip.status == TripStatus.PENDING_APPROVAL],
        current_admin,
        "trip_coordinator",
    )
    is_superadmin = getattr(current_admin.role, "value", current_admin.role) == "superadmin"

    # Batched lookup (not per-row) of return reasons, so trips office
    # sent back for correction show a badge in the list without
    # requiring the coordinator to open each one first.
    trip_ids = [trip.id for trip in trips]
    return_reasons = {}
    fix_info = {}
    if trip_ids:
        returned_reviews = (
            db.query(TripFinanceReview)
            .filter(
                TripFinanceReview.trip_id.in_(trip_ids),
                TripFinanceReview.status == FinanceReviewStatus.RETURNED,
            )
            .all()
        )
        return_reasons = {r.trip_id: r.return_reason for r in returned_reviews}
        fix_info = {r.trip_id: _fix_info(db, r) for r in returned_reviews}

    # Assigned stores per trip, in the coordinator's route order. One
    # store lookup for the whole list rather than one per trip.
    planned_by_trip = {trip.id: _load_planned_store_ids(trip) for trip in trips}
    all_store_ids = {sid for ids in planned_by_trip.values() for sid in ids}
    store_names = (
        {
            store.id: store.name
            for store in db.query(Store).filter(Store.id.in_(all_store_ids)).all()
        }
        if all_store_ids
        else {}
    )

    return [
        {
            "id": trip.id,
            "trip_code": trip.trip_code,
            "ticket_no": trip.ticket_no,
            "trip_code": trip.trip_code,
            "status": trip.status.value,
            "start_time": utc_to_ph(trip.start_time).strftime("%Y-%m-%d %I:%M:%S %p"),
            "stops_count": db.query(TripStop)
            .filter(TripStop.trip_id == trip.id)
            .count(),
            "username": trip.driver.username,
            "return_reason": return_reasons.get(trip.id),
            **(fix_info.get(trip.id) or _fix_info(db, None)),
            "is_manual_entry": trip.id in manual_ids,
            **trip_unit_flags(trip),
            "awaiting_manual_approval": (
                trip.status == TripStatus.PENDING_MANUAL_APPROVAL
            ),
            "for_me": (
                is_superadmin
                if trip.status == TripStatus.PENDING_MANUAL_APPROVAL
                else trip.id in for_me_ids
            ),
            "stores": [
                store_names.get(sid, f"Store #{sid}")
                for sid in planned_by_trip[trip.id]
            ],
        }
        for trip in trips
    ]


# =========================
# APPROVAL PIPELINE (Trip Dashboard list)
#
# Every finished trip and where it sits in the approval chain --
# coordinator (Trip Approvals) -> office (Trip Confirmation) -> finance
# -> approved. Filtered, searched and paged on the server since approved
# trips pile up over time.
# =========================
PIPELINE_STATUSES = {
    TripStatus.PENDING_MANUAL_APPROVAL: "Pending Superadmin (Manual Entry)",
    TripStatus.PENDING_APPROVAL: "Pending Approval",
    TripStatus.PENDING_OFFICE_REVIEW: "Pending Office Approval",
    TripStatus.PENDING_FINANCE_REVIEW: "Pending Finance Approval",
    TripStatus.COMPLETED: "Approved",
    # Only when picked in the filter -- "All statuses" leaves these out.
    TripStatus.CANCELLED: "Cancelled",
}


@router.get("/approval-pipeline")
def get_approval_pipeline(
    status: str | None = Query(None),
    search: str | None = Query(None),
    # Trip Management Dashboard: only trips on this truck type's units.
    truck_type_id: int | None = Query(None),
    trip_group: str | None = Query(None),
    # Trip date (PH), "YYYY-MM-DD", both inclusive -- on the trip's start.
    date_from: str | None = Query(None),
    date_to: str | None = Query(None),
    limit: int = Query(20, ge=1, le=100),
    offset: int = Query(0, ge=0),
    db: Session = Depends(get_db),
    current_admin=Depends(require_role_or_module(roles=["admin", "superadmin", "coordinator_admin", "coordinator"], module_key="trip_management.trip_dashboard")),
):
    from types import SimpleNamespace

    statuses = list(PIPELINE_STATUSES)
    base = scope_trips(
        db.query(Trip), pick_trip_group(allowed_trip_groups(db, current_admin), trip_group)
    ).filter(
        Trip.status.in_(statuses), Trip.is_archived.is_(False)
    )

    # Per-status counts for the filter (before the status filter itself,
    # but after search, so the numbers match what the search finds).
    query = filter_trip_dates(base, None, date_from, date_to)
    if truck_type_id:
        query = query.filter(
            Trip.vehicle_unit_id.in_(
                db.query(VehicleUnit.id).filter(VehicleUnit.truck_type_id == truck_type_id)
            )
        )
    if search and search.strip():
        like = f"%{search.strip()}%"
        store_ids = [
            row[0]
            for row in db.query(Store.id).filter(Store.name.ilike(like)).all()
        ]
        matching_users = (
            db.query(User.id)
            .outerjoin(Employee, Employee.id == User.employee_id)
            .filter(
                or_(
                    User.username.ilike(like),
                    Employee.first_name.ilike(like),
                    Employee.last_name.ilike(like),
                    func.concat(
                        Employee.first_name, " ", Employee.last_name
                    ).ilike(like),
                )
            )
        )
        conditions = [
            Trip.trip_code.ilike(like),
            Trip.ticket_no.ilike(like),
            Trip.driver_id.in_(matching_users),
            # Route rider's name finds the trips they rode along on.
            Trip.id.in_(
                db.query(RouteRide.trip_id).filter(
                    RouteRide.trip_id.isnot(None),
                    RouteRide.rider_user_id.in_(matching_users),
                )
            ),
            # A helper's name finds the trips they helped on.
            Trip.id.in_(
                db.query(TripHelper.trip_id).filter(
                    TripHelper.helper_id.in_(
                        db.query(Employee.id).filter(
                            or_(
                                Employee.first_name.ilike(like),
                                Employee.last_name.ilike(like),
                                func.concat(Employee.first_name, " ", Employee.last_name).ilike(like),
                            )
                        )
                    )
                )
            ),
        ]
        if store_ids:
            conditions.append(
                Trip.id.in_(
                    db.query(TripStop.trip_id).filter(
                        TripStop.store_id.in_(store_ids)
                    )
                )
            )
            conditions.append(Trip.destination_store_id.in_(store_ids))
        query = query.filter(or_(*conditions))

    counts = {key.value: 0 for key in statuses}
    for value, count in (
        query.with_entities(Trip.status, func.count(Trip.id))
        .group_by(Trip.status)
        .all()
    ):
        counts[value.value if hasattr(value, "value") else value] = count

    if status:
        try:
            wanted = TripStatus(status)
        except ValueError:
            raise HTTPException(status_code=400, detail="Invalid status.")
        if wanted not in PIPELINE_STATUSES:
            raise HTTPException(status_code=400, detail="Invalid status.")
        query = query.filter(Trip.status == wanted)
    else:
        query = query.filter(Trip.status != TripStatus.CANCELLED)

    total = query.count()

    # Trip counter: how many of the matching trips were the driver's 1st,
    # 2nd, 3rd or 4th+ trip of that day (same as Trip Document).
    trip_counts = {"1": 0, "2": 0, "3": 0, "4": 0}
    light = [
        SimpleNamespace(id=row[0], driver_id=row[1], start_time=row[2], created_at=row[3])
        for row in query.with_entities(Trip.id, Trip.driver_id, Trip.start_time, Trip.created_at)
    ]
    for nth in _trip_of_day(db, light).values():
        trip_counts[str(min(nth, 4))] += 1

    trips = (
        query.options(
            joinedload(Trip.driver).joinedload(User.employee),
            joinedload(Trip.trip_rate_profile),
            joinedload(Trip.vehicle_unit).joinedload(VehicleUnit.truck_type),
        )
        .order_by(Trip.end_time.desc(), Trip.id.desc())
        .offset(offset)
        .limit(limit)
        .all()
    )

    trip_ids = [trip.id for trip in trips]
    manual_ids = _manual_entry_trip_ids(db, trip_ids)
    # Trips with an approved correction ("Corrected" badge).
    from app.api.admin.trip_corrections import corrected_trip_ids

    corrected_ids = corrected_trip_ids(db, trip_ids)
    # Route riders on these trips (route ride).
    pipeline_riders = riders_of(db, trip_ids)
    # Who cancelled and why (latest cancel log per trip).
    cancels = {}
    for log in (
        db.query(TripBypassLog)
        .filter(
            TripBypassLog.trip_id.in_(trip_ids or [0]),
            TripBypassLog.action.in_(["cancel", "cancel-active"]),
        )
        .order_by(TripBypassLog.id)
    ):
        cancels[log.trip_id] = log
    cancel_users = {
        u.id: u
        for u in db.query(User)
        .options(joinedload(User.employee))
        .filter(User.id.in_([c.performed_by_user_id for c in cancels.values()] or [0]))
    }
    reviews = (
        {
            review.trip_id: review
            for review in db.query(TripFinanceReview)
            .filter(TripFinanceReview.trip_id.in_(trip_ids))
            .all()
        }
        if trip_ids
        else {}
    )
    trip_of_day = _trip_of_day(db, trips)
    planned_by_trip = {trip.id: _load_planned_store_ids(trip) for trip in trips}
    all_store_ids = {sid for ids in planned_by_trip.values() for sid in ids}
    store_names = (
        {
            store.id: store.name
            for store in db.query(Store).filter(Store.id.in_(all_store_ids)).all()
        }
        if all_store_ids
        else {}
    )

    def fmt(dt):
        return utc_to_ph(dt).strftime("%Y-%m-%d %I:%M %p") if dt else None

    items = []
    helpers_by_trip = trip_helpers(db, [t.id for t in trips])
    sources = trip_sources(db, [t.id for t in trips])
    for trip in trips:
        review = reviews.get(trip.id)
        # When the trip reached its current stage.
        stage_at = {
            TripStatus.PENDING_OFFICE_REVIEW: review.submitted_at if review else None,
            TripStatus.PENDING_FINANCE_REVIEW: (
                review.office_reviewed_at if review else None
            ),
            TripStatus.COMPLETED: review.approved_at if review else None,
        }.get(trip.status) or trip.end_time
        items.append(
            {
                "id": trip.id,
                **_truck_type_fields(trip),
                "is_corrected": trip.id in corrected_ids,
                "trip_code": trip.trip_code,
                "ticket_no": trip.ticket_no,
                "driver_id": trip.driver_id,
                "driver_name": _display_name(trip.driver) if trip.driver else None,
                "username": trip.driver.username if trip.driver else None,
                "trip_category": category_label(trip),
                "stores": [
                    store_names.get(sid, f"Store #{sid}")
                    for sid in planned_by_trip[trip.id]
                ],
                "start_time": fmt(trip.start_time),
                "end_time": fmt(trip.end_time),
                "status": trip.status.value,
                "status_label": PIPELINE_STATUSES[trip.status],
                "status_since": fmt(stage_at),
                "is_manual_entry": trip.id in manual_ids,
                "helpers": helpers_by_trip.get(trip.id, []),
                # "app" / "manual" / "bypass" (any step done by the office).
                "source": sources.get(trip.id, {}).get("source", "app"),
                "trip_of_day": trip_of_day.get(trip.id),
                "route_rider_names": [
                    _display_name(ride.rider)
                    for ride in pipeline_riders.get(trip.id, [])
                    if ride.rider
                ],
                **trip_unit_flags(trip),
                "returned": bool(
                    review
                    and review.status == FinanceReviewStatus.RETURNED
                    and trip.status == TripStatus.PENDING_APPROVAL
                ),
                **(
                    {
                        "cancelled_by": (
                            _display_name(cancel_users[cancels[trip.id].performed_by_user_id])
                            if cancels[trip.id].performed_by_user_id in cancel_users
                            else None
                        ),
                        "cancel_reason": cancels[trip.id].reason,
                        "cancelled_while": (
                            "on the road"
                            if cancels[trip.id].action == "cancel-active"
                            else "before it started"
                        ),
                        "cancelled_at": fmt(cancels[trip.id].created_at),
                    }
                    if trip.id in cancels
                    else {}
                ),
            }
        )

    return {
        "items": items,
        "total": total,
        "counts": counts,
        "trip_counts": trip_counts,
        # Add / fix helpers on a finished trip (forgot at dispatch / manual entry).
        "can_edit_helpers": _can_approve_trips(db, current_admin),
    }


# =========================
# GET ACTIVE
# =========================
@router.get("/active")
def get_active_trips(
    trip_group: str | None = Query(None),
    db: Session = Depends(get_db), current_admin=Depends(require_role_or_module(roles=["admin", "superadmin", "coordinator_admin", "coordinator"], module_key="trip_management.trip_dashboard"))
):
    trips = (
        scope_trips(db.query(Trip), pick_trip_group(allowed_trip_groups(db, current_admin), trip_group))
        .options(
            joinedload(Trip.driver),
            joinedload(Trip.dispatched_by).joinedload(User.employee),
        )
        .filter(Trip.status == TripStatus.ACTIVE)
        .order_by(Trip.start_time.desc())
        .all()
    )

    result = []
    trip_of_day = _trip_of_day(db, trips)
    helpers_by_trip = trip_helpers(db, [t.id for t in trips])
    for trip in trips:
        planned_ids = _load_planned_store_ids(trip)
        delivered_ids = _delivered_store_ids(db, trip.id) if planned_ids else set()
        stop_names = (
            {st.id: st.name for st in db.query(Store).filter(Store.id.in_(planned_ids))}
            if planned_ids
            else {}
        )

        result.append(
            {
                "id": trip.id,
                **_truck_type_fields(trip),
                # The route's stores, for Change store (not-delivered ones).
                "stops": [
                    {
                        "store_id": sid,
                        "name": stop_names.get(sid, f"Store #{sid}"),
                        "delivered": sid in delivered_ids,
                    }
                    for sid in planned_ids
                ],
                "trip_code": trip.trip_code,
                "ticket_no": trip.ticket_no,
                "vehicle_unit": (trip.vehicle_unit.unit_code if trip.vehicle_unit else "-"),
                "trip_profile": category_label(trip),
                "status": trip.status.value,
                "current_step": trip.current_step,
                "current_step_label": _current_step_label(trip.current_step),
                "current_stop": _current_stop_name(db, trip),
                "total_stops": len(planned_ids) if planned_ids else None,
                "completed_stops": len(delivered_ids) if planned_ids else None,
                "start_time": utc_to_ph(trip.start_time).strftime("%Y-%m-%d %I:%M:%S %p"),
                "username": trip.driver.username,
                # Who assigned it (web Trip Assignment / mobile Assign Trip).
                "dispatched_by_name": (
                    _display_name(trip.dispatched_by) if trip.dispatched_by else None
                ),
                "started_outside_hub_range": trip.started_outside_hub_range,
                "trip_of_day": trip_of_day.get(trip.id),
                # Helpers on the truck (editable from the dashboard).
                "driver_id": trip.driver_id,
                "helpers": helpers_by_trip.get(trip.id, []),
                **trip_unit_flags(trip),
            }
        )

    return result


# =========================
# GET ASSIGNED (dispatched, driver hasn't checked out yet)
# =========================
@router.get("/assigned")
def get_assigned_trips(
    trip_group: str | None = Query(None),
    db: Session = Depends(get_db), current_admin=Depends(require_role_or_module(roles=["admin", "superadmin", "coordinator_admin", "coordinator"], module_key="trip_management.trip_dashboard"))
):
    trips = (
        scope_trips(db.query(Trip), pick_trip_group(allowed_trip_groups(db, current_admin), trip_group))
        .options(
            joinedload(Trip.driver).joinedload(User.employee),
            joinedload(Trip.dispatched_by).joinedload(User.employee),
            joinedload(Trip.trip_helpers).joinedload(TripHelper.helper),
        )
        .filter(Trip.status == TripStatus.ASSIGNED)
        .order_by(Trip.created_at.desc())
        .all()
    )
    driver_ids = driver_employee_ids(db)  # Driver as Helper tag

    result = []
    route_riders = riders_of(db, [t.id for t in trips])
    trip_of_day = _trip_of_day(db, trips)
    now = datetime.utcnow()
    for trip in trips:
        planned_ids = _load_planned_store_ids(trip)
        hours_since = (
            (now - trip.created_at).total_seconds() / 3600 if trip.created_at else None
        )
        stores_by_id = (
            {
                store.id: store
                for store in db.query(Store)
                .filter(Store.id.in_(planned_ids))
                .all()
            }
            if planned_ids
            else {}
        )
        # In the coordinator's chosen visiting order.
        destination_names = [
            stores_by_id[sid].name for sid in planned_ids if sid in stores_by_id
        ]

        result.append(
            {
                "id": trip.id,
                **_truck_type_fields(trip),
                "trip_code": trip.trip_code,
                "ticket_no": trip.ticket_no,
                "driver_name": _display_name(trip.driver),
                "dispatched_by_name": (
                    _display_name(trip.dispatched_by)
                    if trip.dispatched_by
                    else "-"
                ),
                "vehicle_unit": (
                    trip.vehicle_unit.unit_code if trip.vehicle_unit else "-"
                ),
                "trip_profile": category_label(trip),
                "origin_store": (
                    trip.origin_store.name if trip.origin_store else "-"
                ),
                "destinations": destination_names,
                "current_step": trip.current_step,
                "current_step_label": _current_step_label(trip.current_step),
                # Once the driver has begun Checkout, photos are attached,
                # so the dispatch details are frozen.
                "editable": trip.current_step == "ASSIGNED",
                "trip_of_day": trip_of_day.get(trip.id),
                **trip_unit_flags(trip),
                "driver_id": trip.driver_id,
                # Route riders on this trip (route ride).
                "route_rider_names": [
                    _display_name(ride.rider)
                    for ride in route_riders.get(trip.id, [])
                    if ride.rider
                ],
                "vehicle_unit_id": trip.vehicle_unit_id,
                "origin_store_id": trip.origin_store_id,
                "destination_store_ids": planned_ids,
                "shipment_numbers": _load_shipment_numbers(trip),
                "shipment_stores": _load_shipment_stores(trip),
                "helpers": [
                    {
                        "id": th.helper.id,
                        "name": helper_name(th.helper, driver_ids),
                        "is_driver": is_driver_as_helper(db, th.helper),
                    }
                    for th in trip.trip_helpers
                    if th.helper
                ],
                "dispatched_at": (
                    utc_to_ph(trip.created_at).strftime("%Y-%m-%d %I:%M:%S %p")
                    if trip.created_at
                    else None
                ),
                # Not checked out OVERDUE_HOURS after dispatch.
                "hours_since_dispatch": (
                    round(hours_since, 1) if hours_since is not None else None
                ),
                "is_overdue": hours_since is not None and hours_since > OVERDUE_HOURS,
            }
        )

    return result


# =========================
# CANCEL AN UNSTARTED TRIP
# =========================
# Marker appended to a cancelled trip's ticket_no. ticket_no is UNIQUE, so
# without this the shipment number(s) would stay locked to the cancelled
# trip and the same shipment could never be dispatched again -- which is
# the whole point of cancelling a dispatch made by mistake. The dispatch
# duplicate check skips trips carrying this marker (see dispatch_trip).
CANCELLED_TICKET_MARKER = "(cancelled #"


@router.post("/{trip_id}/cancel")
def cancel_unstarted_trip(
    trip_id: int,
    reason: str = Body(..., embed=True),
    db: Session = Depends(get_db),
    current_admin=Depends(
        require_role_or_module(
            roles=["admin", "superadmin", "coordinator_admin", "coordinator"],
            module_key="trip_management.trip_dashboard",
        )
    ),
):
    """Cancels a trip with a reason: one the driver hasn't started
    (ASSIGNED -- a dispatch made by mistake), or one on the road (ACTIVE,
    from Active Trips). Its vehicle and helpers are released and its
    shipment numbers freed; steps and photos already recorded stay on it
    for the record. Cancelling an ACTIVE trip notifies the superadmins and
    the canceller's Org Chart head (Trip cancellations bell)."""
    reason = reason.strip()
    if not reason:
        raise HTTPException(status_code=400, detail="A reason is required.")

    trip = (
        db.query(Trip)
        .options(
            joinedload(Trip.trip_helpers).joinedload(TripHelper.helper),
            joinedload(Trip.vehicle_unit),
        )
        .filter(Trip.id == trip_id)
        .first()
    )
    if not trip:
        raise HTTPException(status_code=404, detail="Trip not found.")

    if trip.status not in (TripStatus.ASSIGNED, TripStatus.ACTIVE):
        raise HTTPException(
            status_code=400,
            detail=(
                "Only an assigned or active trip can be cancelled -- this one "
                "is already cancelled or finished."
            ),
        )
    was_active = trip.status == TripStatus.ACTIVE
    if was_active:
        ensure_trip_unlocked(db, trip)

    trip.status = TripStatus.CANCELLED
    trip.current_step = "CANCELLED"
    if was_active and not trip.end_time:
        trip.end_time = datetime.utcnow()

    if trip.ticket_no:
        marker = f" {CANCELLED_TICKET_MARKER}{trip.id})"
        trip.ticket_no = trip.ticket_no[: 500 - len(marker)] + marker

    if trip.vehicle_unit:
        trip.vehicle_unit.is_available = True

    for trip_helper in trip.trip_helpers:
        if trip_helper.helper:
            trip_helper.helper.is_available = 1

    db.add(
        TripBypassLog(
            trip_id=trip.id,
            action="cancel-active" if was_active else "cancel",
            performed_by_user_id=current_admin.id,
            reason=reason,
        )
    )

    notified = []
    if was_active:
        canceller = db.get(User, current_admin.id)
        employee = (
            db.query(Employee).filter(Employee.id == canceller.employee_id).first()
            if canceller and canceller.employee_id
            else None
        )
        driver = trip.driver.username if trip.driver else "driver"
        message = (
            f"{_display_name(canceller)} cancelled trip {trip.trip_code or trip.id} "
            f"({driver}) -- {reason}"
        )[:255]
        # NULL recipient = every superadmin; plus the canceller's head.
        recipients = [None]
        head_id = immediate_head(db, employee, canceller)
        head = db.get(User, head_id) if head_id and head_id != current_admin.id else None
        if head:
            # A superadmin head already gets the all-superadmins notice.
            if not _is_superadmin(head):
                recipients.append(head.id)
            notified.append(_display_name(head))
        for recipient in recipients:
            db.add(
                Notification(
                    type="TRIP_CANCELLED",
                    driver_id=trip.driver_id,
                    trip_id=trip.id,
                    ref_id=current_admin.id,
                    recipient_user_id=recipient,
                    message=message,
                    status="PENDING",
                    created_at=datetime.utcnow(),
                )
            )
    db.commit()

    return {
        "message": "Trip cancelled."
        + (
            f" Superadmin{' and ' + ', '.join(notified) if notified else ''} notified."
            if was_active
            else ""
        ),
        "trip_id": trip.id,
    }


# =========================
# TRIP CANCELLATIONS BELL -- active trips cancelled from Active Trips.
# A superadmin sees the ones for all superadmins; a head sees the ones
# addressed to them (their people's cancellations).
# =========================
def _is_superadmin(user: User) -> bool:
    role = user.role.value if hasattr(user.role, "value") else user.role
    return role == "superadmin"


def _cancel_alert_query(db: Session, user: User):
    query = db.query(Notification).filter(
        Notification.type == "TRIP_CANCELLED", Notification.status == "PENDING"
    )
    if _is_superadmin(user):
        return query.filter(
            or_(Notification.recipient_user_id.is_(None), Notification.recipient_user_id == user.id)
        )
    return query.filter(Notification.recipient_user_id == user.id)


@router.get("/cancel-alerts")
def get_trip_cancel_alerts(
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    notices = _cancel_alert_query(db, current_user).order_by(Notification.created_at.desc()).all()
    trips = {
        t.id: t
        for t in db.query(Trip).filter(Trip.id.in_([n.trip_id for n in notices] or [0]))
    }
    return [
        {
            "id": n.id,
            "message": n.message,
            "trip_id": n.trip_id,
            "trip_code": trips[n.trip_id].trip_code if n.trip_id in trips else None,
            "created_at": utc_to_ph(n.created_at).strftime("%b %d, %Y %I:%M %p")
            if n.created_at
            else None,
        }
        for n in notices
    ]


@router.post("/cancel-alerts/{notification_id}/acknowledge")
def acknowledge_trip_cancel_alert(
    notification_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    notice = _cancel_alert_query(db, current_user).filter(Notification.id == notification_id).first()
    if not notice:
        raise HTTPException(status_code=404, detail="Alert not found.")
    notice.status = "ACKNOWLEDGED"
    notice.reviewed_by_admin_id = current_user.id
    notice.reviewed_at = datetime.utcnow()
    db.commit()
    return {"message": "Acknowledged."}


# =========================
# EDIT AN UNSTARTED TRIP'S DISPATCH DETAILS
# =========================
class AssignedTripUpdate(BaseModel):
    driver_id: int
    vehicle_unit_id: int
    origin_store_id: int
    destination_store_ids: list[int]
    shipment_numbers: list[str]
    # {"<shipment no>": [<store id>, ...]} (or one id); required with 2+ stores.
    shipment_stores: dict[str, list[int] | int] = {}
    helper_ids: list[int] = []
    reason: str | None = None
    # Unit other than the driver's own: why. Urgent: label only.
    unit_reason_type: str | None = None
    unit_reason_note: str | None = None
    is_urgent: bool | None = None


@router.put("/{trip_id}/assignment")
def update_assigned_trip(
    trip_id: int,
    payload: AssignedTripUpdate,
    db: Session = Depends(get_db),
    current_admin=Depends(
        require_role_or_module(
            roles=["admin", "superadmin", "coordinator_admin", "coordinator"],
            module_key="trip_management.trip_dashboard",
        )
    ),
):
    """Corrects a dispatch the driver hasn't started working on yet. Same
    rules as dispatching (see dispatch_trip), except the trip's own
    driver, vehicle, helpers and shipment numbers don't count as "already
    taken" against itself. Vehicle/helper availability is swapped over for
    whatever changed."""
    trip = (
        db.query(Trip)
        .options(
            joinedload(Trip.trip_helpers).joinedload(TripHelper.helper),
            joinedload(Trip.vehicle_unit),
        )
        .filter(Trip.id == trip_id)
        .with_for_update()
        .first()
    )
    if not trip:
        raise HTTPException(status_code=404, detail="Trip not found.")
    if trip.status != TripStatus.ASSIGNED or trip.current_step != "ASSIGNED":
        raise HTTPException(
            status_code=400,
            detail=(
                "This trip can no longer be edited -- the driver has "
                "already started it. Use Trip Bypass instead."
            ),
        )

    # ---- shipment numbers (a special trip keeps its ST- code)
    special = is_special_trip(trip)
    shipment_numbers = (
        _load_shipment_numbers(trip)
        if special
        else [n.strip() for n in payload.shipment_numbers if n.strip()]
    )
    if not shipment_numbers:
        raise HTTPException(status_code=400, detail="At least one shipment number is required.")
    bad_number = None if special else _invalid_shipment_number(shipment_numbers)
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

    used = set()
    for other in db.query(Trip.id, Trip.ticket_no, Trip.shipment_numbers).all():
        if other.id == trip.id or CANCELLED_TICKET_MARKER in (other.ticket_no or ""):
            continue
        if other.shipment_numbers:
            try:
                used.update(json.loads(other.shipment_numbers))
            except Exception:
                pass
        elif other.ticket_no:
            used.add(other.ticket_no)
    duplicate = next((n for n in shipment_numbers if n in used), None)
    if duplicate:
        raise HTTPException(
            status_code=400, detail=f'Shipment number "{duplicate}" already exists.'
        )

    # ---- destinations
    dest_ids = payload.destination_store_ids
    if not dest_ids:
        raise HTTPException(status_code=400, detail="Select at least one destination store.")
    if len(dest_ids) != len(set(dest_ids)):
        raise HTTPException(status_code=400, detail="Duplicate stores selected.")
    if len(dest_ids) > MAX_PLANNED_STOPS:
        raise HTTPException(
            status_code=400,
            detail=f"Maximum of {MAX_PLANNED_STOPS} destination stores allowed.",
        )
    stores_by_id = {
        st.id: st for st in db.query(Store).filter(Store.id.in_(dest_ids)).all()
    }
    for sid in dest_ids:
        if sid not in stores_by_id:
            raise HTTPException(status_code=400, detail=f"Store {sid} not found.")
    shipment_store_map = (
        {}
        if special
        else _parse_shipment_stores(payload.shipment_stores, shipment_numbers, dest_ids)
    )
    primary_store = stores_by_id[dest_ids[0]]

    # ---- driver
    driver = (
        db.query(User)
        .options(joinedload(User.employee))
        .filter(User.id == payload.driver_id, driver_user_condition())
        .first()
    )
    if not driver or not driver.employee:
        raise HTTPException(status_code=400, detail="Selected driver not found.")
    if driver.id != trip.driver_id:
        ensure_driver(db, current_admin, driver)
        busy = (
            db.query(Trip.id)
            .filter(
                Trip.driver_id == driver.id,
                Trip.id != trip.id,
                Trip.status.in_([TripStatus.ASSIGNED, TripStatus.ACTIVE]),
            )
            .first()
        )
        if busy:
            raise HTTPException(
                status_code=400, detail="This driver already has a trip in progress."
            )

    # ---- vehicle (its own current one is held by this trip, so allowed)
    vehicle = (
        db.query(VehicleUnit)
        .filter(VehicleUnit.id == payload.vehicle_unit_id, VehicleUnit.is_active.is_(True))
        .first()
    )
    if not vehicle or (
        vehicle.id != trip.vehicle_unit_id and not vehicle.is_available
    ):
        raise HTTPException(status_code=400, detail="Selected vehicle is unavailable.")
    unit_changed = vehicle.id != trip.vehicle_unit_id or driver.id != trip.driver_id
    if unit_changed:
        new_reason_type, new_reason = check_unit_for_trip(
            db, driver.id, vehicle, payload.unit_reason_type, payload.unit_reason_note
        )

    origin = db.query(Store).filter(Store.id == payload.origin_store_id).first()
    # Any location: hub, supplier (pick-up) or customer (e.g. returns).
    if not origin:
        raise HTTPException(status_code=400, detail="Pick a start point.")

    # Customer Chart: the first destination's customer + tier and the
    # category / lane rate that pays it (app/services/customer_tiers.py).
    plan = plan_trip(
        db,
        [stores_by_id[sid] for sid in dest_ids],
        origin,
        vehicle,
        utc_to_ph(trip.start_time or trip.created_at or datetime.utcnow()).date(),
    )

    # ---- helpers
    if len(payload.helper_ids) != len(set(payload.helper_ids)):
        raise HTTPException(status_code=400, detail="Duplicate helpers selected.")
    if len(payload.helper_ids) > 3:
        raise HTTPException(status_code=400, detail="Maximum of 3 helpers allowed.")
    current_helper_ids = {th.helper_id for th in trip.trip_helpers}
    allowed_departments = _helper_departments_for(driver.employee.department)
    new_helpers = {}
    for hid in payload.helper_ids:
        helper = db.query(Employee).filter(Employee.id == hid).first()
        if not helper:
            raise HTTPException(status_code=404, detail=f"Helper {hid} not found.")
        if is_driver_as_helper(db, helper):
            # Driver as Helper: busy checks are in check_trip_crew.
            new_helpers[hid] = helper
            continue
        if is_also_helper(helper):
            # Also works as helper (any department).
            if hid not in current_helper_ids and not helper.is_available:
                raise HTTPException(status_code=400, detail=f"{helper.first_name} is unavailable.")
            new_helpers[hid] = helper
            continue
        if (helper.position or "").upper() != "HELPER":
            raise HTTPException(status_code=400, detail="Invalid helper position.")
        if helper.department not in allowed_departments:
            raise HTTPException(status_code=400, detail="Helper department mismatch.")
        if hid not in current_helper_ids and not helper.is_available:
            raise HTTPException(
                status_code=400, detail=f"{helper.first_name} is unavailable."
            )
        new_helpers[hid] = helper
    check_trip_crew(
        db,
        driver,
        payload.helper_ids,
        trip_id=trip.id,
        keep_helper_ids=current_helper_ids,
    )

    # ---- what changed
    changes = []
    if driver.id != trip.driver_id:
        changes.append("driver")
    if vehicle.id != trip.vehicle_unit_id:
        changes.append("vehicle")
    if origin.id != trip.origin_store_id:
        changes.append("origin hub")
    old_numbers = _load_shipment_numbers(trip)
    if shipment_numbers != old_numbers:
        # Old -> new kept in the log so Cancelled Trips can follow a
        # shipment to its new number.
        changes.append(
            f"shipment numbers ({', '.join(old_numbers)} -> {', '.join(shipment_numbers)})"
        )
    if dest_ids != _load_planned_store_ids(trip):
        changes.append("destinations")
    elif shipment_store_map != _load_shipment_stores(trip):
        changes.append("shipment stores")
    if set(payload.helper_ids) != current_helper_ids:
        changes.append("helpers")
    if payload.is_urgent is not None and bool(payload.is_urgent) != bool(trip.is_urgent):
        changes.append("urgent")
    if not changes:
        raise HTTPException(status_code=400, detail="No changes to save.")

    # ---- apply
    if unit_changed:
        trip.unit_reason_type, trip.unit_reason = new_reason_type, new_reason
    if payload.is_urgent is not None:
        trip.is_urgent = bool(payload.is_urgent)
    if vehicle.id != trip.vehicle_unit_id:
        if trip.vehicle_unit:
            trip.vehicle_unit.is_available = True
        vehicle.is_available = False

    for th in list(trip.trip_helpers):
        if th.helper_id not in new_helpers:
            if th.helper:
                th.helper.is_available = 1
            db.delete(th)
    for hid, helper in new_helpers.items():
        if hid not in current_helper_ids:
            helper.is_available = 0
            db.add(TripHelper(trip_id=trip.id, helper_id=hid))

    trip.driver_id = driver.id
    trip.vehicle_unit_id = vehicle.id
    trip.origin_store_id = origin.id
    trip.destination_store_id = primary_store.id
    trip.planned_store_ids = json.dumps(dest_ids)
    apply_plan(trip, plan)
    trip.shipment_numbers = json.dumps(shipment_numbers)
    trip.shipment_stores = json.dumps(shipment_store_map)
    trip.ticket_no = ", ".join(shipment_numbers)

    summary = "Edited " + ", ".join(changes) + "."
    if payload.reason and payload.reason.strip():
        summary += f" {payload.reason.strip()}"
    db.add(
        TripBypassLog(
            trip_id=trip.id,
            action="edit",
            performed_by_user_id=current_admin.id,
            reason=summary,
        )
    )
    db.commit()

    return {"message": "Trip updated.", "trip_id": trip.id, "changed": changes}


# =========================
# EDIT HELPERS -- Assigned or Active trip (Trip Dashboard)
# =========================
def set_trip_helpers(db: Session, trip: Trip, helper_ids, actor, reason: str | None = None,
                     label: str = "Edited helpers") -> str:
    """Puts these helpers on the trip (same rules as dispatch while it's
    assigned / on the road: helpers or Driver as Helper, max 3, nobody busy
    on another trip; a finished trip only checks the payroll lock). Logged
    on the trip; doesn't commit. Also used when a helper change request is
    approved (app/api/admin/trip_corrections.py)."""
    finished = trip.status not in (TripStatus.ASSIGNED, TripStatus.ACTIVE)
    helper_ids = [int(h) for h in helper_ids]
    if len(helper_ids) != len(set(helper_ids)):
        raise HTTPException(status_code=400, detail="Duplicate helpers selected.")
    if len(helper_ids) > 3:
        raise HTTPException(status_code=400, detail="Maximum of 3 helpers allowed.")

    current = {th.helper_id: th for th in trip.trip_helpers}
    if set(helper_ids) == set(current):
        raise HTTPException(status_code=400, detail="No changes to save.")

    new_helpers = {}
    for hid in helper_ids:
        helper = db.get(Employee, hid)
        if not helper or not helper.is_active:
            raise HTTPException(status_code=404, detail=f"Helper {hid} not found.")
        if not can_be_helper(db, helper):
            raise HTTPException(status_code=400, detail=f"{helper.first_name} can't be a helper.")
        if (
            not finished
            and hid not in current
            and not helper.is_available
            and not is_driver_as_helper(db, helper)
        ):
            raise HTTPException(status_code=400, detail=f"{helper.first_name} is out on another trip.")
        new_helpers[hid] = helper

    if finished:
        from app.services.payroll_lock import ensure_trip_unlocked, ensure_unlocked
        from app.utils.timezone import utc_to_ph_date

        ensure_trip_unlocked(db, trip, "this trip")
        day = utc_to_ph_date(trip.start_time or trip.created_at)
        for hid in helper_ids:
            if hid not in current:
                ensure_unlocked(db, hid, day, "this trip")

    driver = db.get(User, trip.driver_id)
    if not finished:
        check_trip_crew(db, driver, helper_ids, trip_id=trip.id, keep_helper_ids=set(current))
    busy_elsewhere = {} if finished else out_as_helper(
        db, [h for h in helper_ids if h not in current], exclude_trip_id=trip.id
    )
    if busy_elsewhere:
        hid, code = next(iter(busy_elsewhere.items()))
        raise HTTPException(
            status_code=400,
            detail=f"{new_helpers[hid].first_name} is already a helper on {code}.",
        )

    def names(ids_):
        return ", ".join(
            f"{e.first_name} {e.last_name}".strip()
            for e in (new_helpers.get(i) or (current[i].helper if i in current else None) for i in ids_)
            if e
        ) or "none"

    before = names(list(current))
    for hid, th in list(current.items()):
        if hid not in new_helpers:
            if th.helper and not finished:
                th.helper.is_available = 1
            db.delete(th)
    for hid, helper in new_helpers.items():
        if hid not in current:
            if not finished:
                helper.is_available = 0
            db.add(TripHelper(trip_id=trip.id, helper_id=hid))

    summary = f"{label}: {before} -> {names(helper_ids)}."
    if reason and reason.strip():
        summary += f" {reason.strip()}"
    db.add(
        TripBypassLog(
            trip_id=trip.id,
            action="edit",
            performed_by_user_id=actor.id,
            reason=summary[:2000],
        )
    )
    db.flush()
    return summary


class TripHelpersUpdate(BaseModel):
    helper_ids: list[int]
    reason: str | None = None


@router.put("/{trip_id}/helpers")
def update_trip_helpers(
    trip_id: int,
    payload: TripHelpersUpdate,
    db: Session = Depends(get_db),
    current_admin=Depends(
        require_role_or_module(
            roles=["admin", "superadmin", "coordinator_admin", "coordinator"],
            module_key="trip_management.trip_dashboard",
        )
    ),
):
    """Fix a trip's helpers while it's assigned or on the road. Same rules
    as dispatch: helpers (or drivers, Driver as Helper), max 3, nobody busy
    on another trip. Logged like any trip edit."""
    trip = (
        db.query(Trip)
        .options(joinedload(Trip.trip_helpers).joinedload(TripHelper.helper))
        .filter(Trip.id == trip_id)
        .first()
    )
    if not trip:
        raise HTTPException(status_code=404, detail="Trip not found.")
    # Finished trips (forgot a helper at dispatch / on a manual entry):
    # trip approvers only, never cancelled or in a locked payroll, and the
    # helpers' availability isn't touched (the trip is over).
    finished = trip.status not in (TripStatus.ASSIGNED, TripStatus.ACTIVE)
    if finished:
        if trip.status == TripStatus.CANCELLED or trip.is_archived:
            raise HTTPException(status_code=400, detail="This trip is cancelled.")
        if not _can_approve_trips(db, current_admin):
            raise HTTPException(
                status_code=403,
                detail="Only trip approvers can change the helpers on a finished trip.",
            )
    # On the road: helpers change only through a helper change request
    # (Trip Corrections), approved up the Org Chart from the driver's unit
    # -- superadmin included (they can approve it at any step).
    if trip.status == TripStatus.ACTIVE:
        raise HTTPException(
            status_code=403,
            detail="Helpers on a trip on the road change through a helper change request (Trip Corrections).",
        )
    set_trip_helpers(db, trip, payload.helper_ids, current_admin, payload.reason)
    db.commit()
    return {
        "message": "Helpers updated.",
        "trip_id": trip.id,
        "helpers": trip_helpers(db, [trip.id]).get(trip.id, []),
    }


# =========================
# APPROVE TRIP
# =========================

@router.post("/{trip_id}/approve")
def approve_trip(
    trip_id: int,
    remarks: str = Body(..., embed=True),
    db: Session = Depends(get_db),
    current_admin=Depends(require_role_or_module(roles=["admin", "superadmin", "coordinator_admin"], module_key="trip_management.trips")),
):
    # =========================================================
    # 1. GET TRIP
    # =========================================================

    trip = (
        db.query(Trip)
        .filter(Trip.id == trip_id)
        .first()
    )

    if not trip:
        raise HTTPException(
            status_code=404,
            detail="Trip not found",
        )
    ensure_trip_unlocked(db, trip, "this trip")

    # =========================================================
    # 2. VERIFY TRIP IS WAITING FOR COORDINATOR
    # =========================================================

    if trip.status != TripStatus.PENDING_APPROVAL:
        raise HTTPException(
            status_code=400,
            detail="Trip is not pending coordinator approval",
        )

    # =========================================================
    # 3. VALIDATE COORDINATOR REMARKS
    # =========================================================

    if not remarks or not remarks.strip():
        raise HTTPException(
            status_code=400,
            detail="Coordinator remarks are required",
        )

    # =========================================================
    # 4. PREVENT DUPLICATE REVIEW RECORD -- UNLESS OFFICE SENT IT BACK
    #
    # trip_id is unique on tpc_trip_finance_reviews, so a trip that has
    # already been through the review cycle once still has a row here.
    # If office sent it back for correction (status RETURNED), this is
    # a legitimate re-approval -- reuse that same row instead of
    # blocking. Any other existing status means the trip shouldn't be
    # PENDING_APPROVAL at all (data inconsistency), so still block.
    # =========================================================

    existing_review = (
        db.query(TripFinanceReview)
        .filter(
            TripFinanceReview.trip_id == trip.id
        )
        .first()
    )

    if existing_review and existing_review.status != FinanceReviewStatus.RETURNED:
        raise HTTPException(
            status_code=400,
            detail="Trip already has a review record",
        )
    if existing_review and existing_review.resolver_user_id and not existing_review.resolved_at:
        resolver = db.get(User, existing_review.resolver_user_id)
        raise HTTPException(
            status_code=400,
            detail=(
                f"This trip is with {_display_name(resolver) if resolver else 'a coordinator'} "
                "to fix. Wait for them to mark it fixed, or take it back first."
            ),
        )

    # =========================================================
    # 5. SET COORDINATOR SETTLEMENT DATE
    # =========================================================

    now = datetime.utcnow()

    # =========================================================
    # 6. MOVE TRIP TO OFFICE REVIEW
    # =========================================================

    trip.status = TripStatus.PENDING_OFFICE_REVIEW

    # =========================================================
    # 7. CREATE OR REUSE REVIEW RECORD
    # =========================================================

    if existing_review:
        review = existing_review
        review.coordinator_id = current_admin.id
        review.coordinator_remarks = remarks.strip()
        review.coordinator_settlement_date = now
        review.status = FinanceReviewStatus.OFFICE_REVIEW
    else:
        review = TripFinanceReview(
            trip_id=trip.id,
            coordinator_id=current_admin.id,
            coordinator_remarks=remarks.strip(),
            coordinator_settlement_date=now,
            status=FinanceReviewStatus.OFFICE_REVIEW,
        )
        db.add(review)

    # =========================================================
    # 8. UPDATE EXISTING TRIP COMPLETION NOTIFICATION
    # =========================================================

    notification = (
        db.query(Notification)
        .filter(
            Notification.trip_id == trip.id,
            Notification.type == "TRIP_COMPLETED",
            Notification.status == "PENDING",
        )
        .first()
    )

    if notification:
        notification.status = "APPROVED"
        notification.reviewed_by_admin_id = current_admin.id
        notification.reviewed_at = now

    # =========================================================
    # 9. SAVE CHANGES
    # =========================================================

    db.commit()

    db.refresh(trip)
    db.refresh(review)

    # =========================================================
    # 10. RESPONSE
    # =========================================================

    coordinator_name = _display_name(current_admin)

    return {
        "message": (
            f"Trip approved by {coordinator_name} "
            "and sent for office review"
        ),
        "trip_id": trip.id,
        "trip_status": trip.status.value,
        "review_status": review.status.value,
        "coordinator_id": review.coordinator_id,
        "coordinator_name": coordinator_name,
        "coordinator_settlement_date": (
            review.coordinator_settlement_date
        ),
    }

@router.post("/{trip_id}/reject")
def reject_trip(
    trip_id: int,
    db: Session = Depends(get_db),
    current_admin=Depends(require_role_or_module(roles=["admin", "superadmin", "coordinator_admin"], module_key="trip_management.trips")),
):

    trip = (
        db.query(Trip)
        .options(
            joinedload(Trip.trip_helpers),
            joinedload(Trip.vehicle_unit),
        )
        .filter(Trip.id == trip_id)
        .first()
    )

    if not trip:
        raise HTTPException(status_code=404, detail="Trip not found.")
    ensure_trip_unlocked(db, trip, "this trip")

    if trip.status != TripStatus.PENDING_APPROVAL:
        raise HTTPException(status_code=400, detail="Trip not pending approval.")

    trip.status = TripStatus.CANCELLED
    # Who rejected it (Cancelled Trips).
    db.add(
        TripBypassLog(
            trip_id=trip.id,
            action="reject-approval",
            performed_by_user_id=current_admin.id,
        )
    )

    notification = (
        db.query(Notification)
        .filter(
            Notification.trip_id == trip.id,
            Notification.type == "TRIP_COMPLETED",
            Notification.status == "PENDING",
        )
        .first()
    )

    if notification:
        notification.status = "REJECTED"
        notification.reviewed_by_admin_id = current_admin.id
        notification.reviewed_at = datetime.utcnow()

    for trip_helper in trip.trip_helpers:
        if trip_helper.helper:
            trip_helper.helper.is_available = True

    if trip.vehicle_unit:
        trip.vehicle_unit.is_available = True

    db.commit()

    return {"message": "Trip rejected."}


# =========================
# REVIEW TRIP
# =========================
@router.get("/{trip_id}/review")
def review_trip(
    trip_id: int,
    db: Session = Depends(get_db),
    # Read-only. Also the Trip Dashboard's View (Trip Approval Status) and
    # Trip Document's View, so whoever can see those lists can open a
    # trip's details.
    current_admin=Depends(require_role_or_module(roles=["admin", "superadmin", "coordinator_admin", "coordinator", "office_admin"], module_key=["trip_management.trips", "trip_management.trip_dashboard", "trip_management.office_trip_review"])),
):
    # =========================================================
    # 1. GET TRIP + RELATED DATA
    # =========================================================
    trip = (
        db.query(Trip)
        .options(
            joinedload(Trip.driver).joinedload(User.employee),
            joinedload(Trip.origin_store),
            joinedload(Trip.vehicle_unit),
            joinedload(Trip.trip_rate_profile),
            joinedload(Trip.stops).joinedload(TripStop.store),
        )
        .filter(Trip.id == trip_id)
        .first()
    )

    if not trip:
        raise HTTPException(
            status_code=404,
            detail="Trip not found.",
        )

    # If office sent this trip back with a reason, surface it here so
    # the coordinator sees why before re-reviewing/re-approving.
    finance_review = (
        db.query(TripFinanceReview)
        .filter(TripFinanceReview.trip_id == trip_id)
        .first()
    )

    # =========================================================
    # 2. GET TRIP HELPERS
    # =========================================================
    trip_helpers = (
        db.query(Employee)
        .join(
            TripHelper,
            TripHelper.helper_id == Employee.id,
        )
        .filter(
            TripHelper.trip_id == trip_id,
        )
        .all()
    )

    driver_ids = driver_employee_ids(db)
    helpers_data = [
        {
            "id": helper.id,
            "first_name": helper.first_name,
            "last_name": helper.last_name,
            # Driver as Helper: shown with a tag.
            "is_driver_as_helper": helper.id in driver_ids
            and (helper.position or "").upper() != "HELPER",
        }
        for helper in trip_helpers
    ]

    # =========================================================
    # 3. GET CHECKOUT PHOTOS (Invoice + LM -- each may have multiple
    # pages, plus the single LM stamped/marked "checkout")
    #
    # Expected:
    # entity_type   = trip
    # entity_id     = trip_id
    # document_type = INVOICE_PHOTO / LM_MANIFEST_PHOTO /
    #                  LM_CHECKOUT_STAMPED_PHOTO
    # =========================================================
    checkout_photos = (
        db.query(File)
        .filter(
            File.entity_type == "trip",
            File.entity_id == trip_id,
            File.document_type.in_(
                ["INVOICE_PHOTO", "LM_MANIFEST_PHOTO", "LM_CHECKOUT_STAMPED_PHOTO"]
            ),
        )
        .order_by(File.id.asc())
        .all()
    )

    invoice_photos = [
        {"id": f.id, "url": f.file_url}
        for f in checkout_photos
        if f.document_type == "INVOICE_PHOTO"
    ]
    lm_photos = [
        {"id": f.id, "url": f.file_url}
        for f in checkout_photos
        if f.document_type == "LM_MANIFEST_PHOTO"
    ]
    lm_checkout_stamped_photo = next(
        (
            {"id": f.id, "url": f.file_url}
            for f in reversed(checkout_photos)
            if f.document_type == "LM_CHECKOUT_STAMPED_PHOTO"
        ),
        None,
    )

    # =========================================================
    # 4. GET END TRIP / STAMPED INVOICE PHOTO
    #
    # Expected:
    # entity_type   = trip
    # entity_id     = trip_id
    # document_type = STAMPED_INVOICE_PHOTO
    #
    # Example path:
    # /uploads/trips/49/end/xxx.jpg
    # =========================================================
    stamped_invoice_photo = (
        db.query(File)
        .filter(
            File.entity_type == "trip",
            File.entity_id == trip_id,
            File.document_type == "STAMPED_INVOICE_PHOTO",
        )
        .order_by(File.id.desc())
        .first()
    )

    # =========================================================
    # 5. GET GPS LOGS
    # =========================================================
    gps_logs = (
        db.query(GPSLog)
        .filter(
            GPSLog.trip_id == trip_id,
        )
        .order_by(
            GPSLog.created_at.asc(),
        )
        .limit(5000)
        .all()
    )

    gps_logs_data = [
        {
            "id": log.id,
            "action_type": (
                log.action_type.value
                if hasattr(log.action_type, "value")
                else log.action_type
            ),
            "actual_lat": (
                float(log.actual_lat)
                if log.actual_lat is not None
                else None
            ),
            "actual_long": (
                float(log.actual_long)
                if log.actual_long is not None
                else None
            ),
            "accuracy": log.accuracy,
            "speed": log.speed,
            "created_at": (
                log.created_at.isoformat()
                if log.created_at
                else None
            ),
        }
        for log in gps_logs
    ]

    # =========================================================
    # 6. UTC -> PH TIME FORMATTER
    # =========================================================
    def to_ph(dt):
        if not dt:
            return None

        return utc_to_ph(dt).strftime(
            "%b %d, %Y, %I:%M %p"
        )

    # =========================================================
    # 7. SORT STOPS BY CHECK-IN TIME
    # =========================================================
    sorted_stops = sorted(
        trip.stops,
        key=lambda x: (
            x.check_in_time
            or datetime.min
        ),
    )

    # =========================================================
    # 8. GET ALL STOP IDS
    # =========================================================
    stop_ids = [
        stop.id
        for stop in sorted_stops
    ]

    # =========================================================
    # 9. GET ALL DELIVERY PROOF PHOTOS
    #
    # Expected:
    # entity_type   = trip_stop
    # entity_id     = stop.id
    # document_type = DELIVERY_PROOF_PHOTO
    #
    # Example:
    # Trip ID = 49
    # Stop ID = 45
    #
    # File path:
    # /uploads/trips/49/pod/45/xxx.jpg
    #
    # Database:
    # entity_type = trip_stop
    # entity_id   = 45
    # =========================================================
    delivery_proof_photos = []

    if stop_ids:
        delivery_proof_photos = (
            db.query(File)
            .filter(
                File.entity_type == "trip_stop",
                File.entity_id.in_(stop_ids),
                File.document_type
                == "DELIVERY_PROOF_PHOTO",
            )
            .order_by(
                File.id.desc(),
            )
            .all()
        )

    # =========================================================
    # 9.5 GET ALL UNLOADING PHOTOS
    #
    # Expected:
    # entity_type   = trip_stop
    # entity_id     = stop.id
    # document_type = UNLOADING_PHOTO
    # =========================================================
    unloading_photos = []

    if stop_ids:
        unloading_photos = (
            db.query(File)
            .filter(
                File.entity_type == "trip_stop",
                File.entity_id.in_(stop_ids),
                File.document_type == "UNLOADING_PHOTO",
            )
            .order_by(File.id.desc())
            .all()
        )

    # =========================================================
    # 10. CREATE POD + UNLOADING LOOKUPS
    #
    # Example:
    #
    # {
    #     45: "http://localhost:8000/uploads/trips/49/pod/45/a.jpg",
    #     46: "http://localhost:8000/uploads/trips/49/pod/46/b.jpg"
    # }
    #
    # Because photos are ordered newest first,
    # only keep the newest photo for each stop.
    # =========================================================
    delivery_proof_by_stop_id = {}

    for photo in delivery_proof_photos:
        if (
            photo.entity_id
            not in delivery_proof_by_stop_id
        ):
            delivery_proof_by_stop_id[photo.entity_id] = {
                "id": photo.id,
                "url": photo.file_url,
            }

    unloading_photo_by_stop_id = {}

    for photo in unloading_photos:
        if photo.entity_id not in unloading_photo_by_stop_id:
            unloading_photo_by_stop_id[photo.entity_id] = {
                "id": photo.id,
                "url": photo.file_url,
            }

    # =========================================================
    # 11. BUILD STOPS DATA
    # =========================================================
    stops_data = []

    for stop in sorted_stops:
        stops_data.append(
            {
                # TripStop ID
                "id": stop.id,

                # Store information
                "store_id": stop.store_id,
                "store_name": (
                    stop.store.name
                    if stop.store
                    else "Unknown"
                ),
                "shipment_numbers": shipments_for_store(trip, stop.store_id),

                # CHECKED_IN / UNLOADING / DELIVERED
                "status": (
                    stop.status.value
                    if hasattr(stop.status, "value")
                    else stop.status
                ),

                # Check-in / Check-out
                "check_in_time": to_ph(
                    stop.check_in_time
                ),
                "check_out_time": to_ph(
                    stop.check_out_time
                ),

                # Actual recorded GPS
                "lat_in": stop.lat_in,
                "long_in": stop.long_in,
                "lat_out": stop.lat_out,
                "long_out": stop.long_out,

                # Official store coordinates
                "store_lat": (
                    stop.store.latitude
                    if stop.store
                    else None
                ),
                "store_long": (
                    stop.store.longitude
                    if stop.store
                    else None
                ),

                # Allowed GPS radius
                "allowed_radius": (
                    stop.store.allowed_radius_meters
                    if stop.store
                    else None
                ),

                # Unloading photo
                "unloading_photo": unloading_photo_by_stop_id.get(stop.id),

                # POD / Delivery Proof
                "delivery_proof_photo": (
                    delivery_proof_by_stop_id.get(
                        stop.id
                    )
                ),
            }
        )

    # =========================================================
    # 11.5 PLANNED STOPS (the coordinator's full route, set at dispatch --
    # like a parcel tracker, shows every stop on the itinerary, not just
    # the ones already visited).
    # =========================================================
    planned_ids = _load_planned_store_ids(trip)
    delivered_ids = _delivered_store_ids(db, trip.id) if planned_ids else set()
    planned_stores_data = []
    next_store = None
    if planned_ids:
        stores_by_id = {
            store.id: store
            for store in db.query(Store).filter(Store.id.in_(planned_ids)).all()
        }
        planned_stores_data = [
            {
                "store_id": sid,
                "store_name": stores_by_id[sid].name if sid in stores_by_id else None,
                "shipment_numbers": shipments_for_store(trip, sid),
                "delivered": sid in delivered_ids,
            }
            for sid in planned_ids
        ]
        next_store = next(
            (s["store_name"] for s in planned_stores_data if not s["delivered"]),
            None,
        )

    # =========================================================
    # 12. RETURN COMPLETE TRIP REVIEW DATA
    # =========================================================
    return {
        "bypass_remarks": serialize_bypass_remarks(db, trip.id),
        "added_remarks": serialize_trip_remarks(db, trip.id),
        # -------------------------
        # TRIP
        # -------------------------
        "trip_id": trip.id,
        "trip_code": trip.trip_code,
        "ticket_no": trip.ticket_no,
        # Superadmin corrections: shown as "old -> new" in the View.
        "shipment_edits": shipment_edits(db, trip.id),
        "trip_code": trip.trip_code,
        # One-off rate (typed by the coordinator, any trip), and whether this
        # user can set / change it (Trip Dispatch access).
        **special_rate_info(db, trip),
        "can_set_special_rate": trip.status != TripStatus.CANCELLED
        and _can_dispatch(db, current_admin)
        and can_set_one_off_rate(db, current_admin),
        "current_step": trip.current_step,
        **trip_unit_flags(trip),
        "current_step_label": _current_step_label(trip.current_step),
        "current_stop": _current_stop_name(db, trip),
        "is_manual_entry": bool(_manual_entry_trip_ids(db, [trip.id])),
        # Trip Details badge: Driver App / Manual Entry / Bypass (+ steps).
        **trip_sources(db, [trip.id]).get(trip.id, {"source": "app", "bypassed_steps": []}),
        "status": (
            trip.status.value
            if hasattr(trip.status, "value")
            else trip.status
        ),

        # -------------------------
        # VEHICLE
        # -------------------------
        "vehicle": (
            {
                "id": trip.vehicle_unit.id,
                "unit_code": (
                    trip.vehicle_unit.unit_code
                ),
                "plate_number": (
                    trip.vehicle_unit.plate_number
                ),
            }
            if trip.vehicle_unit
            else None
        ),

        # -------------------------
        # TRIP RATE PROFILE
        # -------------------------
        "trip_rate_profile": (
            {
                "id": (
                    trip.trip_rate_profile.id
                ),
                "profile_name": (
                    trip.trip_rate_profile.profile_name
                ),
                "helper_count": (
                    trip.trip_rate_profile.helper_count
                ),
            }
            if trip.trip_rate_profile
            else None
        ),

        # -------------------------
        # DRIVER
        # -------------------------
        "driver_first_name": (
            trip.driver.employee.first_name
            if trip.driver
            and trip.driver.employee
            else "-"
        ),

        "driver_last_name": (
            trip.driver.employee.last_name
            if trip.driver
            and trip.driver.employee
            else "-"
        ),

        # -------------------------
        # HELPERS
        # -------------------------
        "helpers": helpers_data,

        # -------------------------
        # ORIGIN
        # -------------------------
        "origin_store": (
            trip.origin_store.name
            if trip.origin_store
            else "-"
        ),

        "origin_lat": (
            trip.origin_store.latitude
            if trip.origin_store
            else None
        ),

        "origin_long": (
            trip.origin_store.longitude
            if trip.origin_store
            else None
        ),

        # -------------------------
        # TIMES
        # -------------------------
        "start_time": to_ph(
            trip.start_time
        ),

        "end_time": to_ph(
            trip.end_time
        ),

        # -------------------------
        # TRIP PHOTOS
        # -------------------------
        # Checkout photos (may be multiple pages each for Invoice/LM)
        "invoice_photos": invoice_photos,
        "lm_photos": lm_photos,
        "lm_checkout_stamped_photo": lm_checkout_stamped_photo,

        "stamped_invoice_photo": (
            {"id": stamped_invoice_photo.id, "url": stamped_invoice_photo.file_url}
            if stamped_invoice_photo
            else None
        ),

        # -------------------------
        # STOPS + POD (actual TripStop rows visited so far)
        # -------------------------
        "stops": stops_data,

        # -------------------------
        # PLANNED ROUTE (parcel-tracker style -- every stop the
        # coordinator picked at dispatch, delivered or not)
        # -------------------------
        "planned_stores": planned_stores_data,
        "total_stops": len(planned_ids) if planned_ids else None,
        "completed_stops": len(delivered_ids) if planned_ids else None,
        "next_store": next_store,

        # -------------------------
        # GPS ROUTE
        # -------------------------
        "gps_logs": gps_logs_data,

        # -------------------------
        # RETURNED-FOR-CORRECTION (set only if office sent this trip
        # back -- see return_trip_to_approval in app/api/office/trips.py)
        # -------------------------
        "return_reason": (
            finance_review.return_reason
            if finance_review
            and finance_review.status == FinanceReviewStatus.RETURNED
            else None
        ),
        "returned_at": (
            to_ph(finance_review.returned_at)
            if finance_review
            and finance_review.status == FinanceReviewStatus.RETURNED
            else None
        ),
        # Handed to a coordinator to fix (see send_to_coordinator)
        **_fix_info(
            db,
            finance_review
            if finance_review and finance_review.status == FinanceReviewStatus.RETURNED
            else None,
        ),
        "dispatched_by_user_id": trip.dispatched_by_user_id,
        # Trip Dashboard -> trip details: "Add store" (forgotten at dispatch).
        "can_add_store": _can_add_store(db, current_admin, trip),
    }


# =========================
# OVERRIDE A TRIP DOCUMENT PHOTO
#
# Lets a coordinator replace a specific uploaded photo (invoice, LM,
# stamped LM, unloading, POD, stamped invoice) in place -- e.g. the
# driver photographed the wrong document, or the shot is unreadable.
# The File row itself is reused (same id, same document_type), only
# file_url changes -- so every existing screen that already reads that
# document_type keeps working with no further changes.
# =========================
@router.post("/files/{file_id}/replace")
def replace_trip_file(
    file_id: int,
    photo: UploadFile = FastAPIFile(...),
    db: Session = Depends(get_db),
    # A coordinator may too, but only on a trip handed to them to fix
    # (checked below).
    current_admin=Depends(require_role_or_module(roles=["admin", "superadmin", "coordinator_admin", "coordinator"], module_key=["trip_management.trips", "trip_management.trip_dashboard"])),
):
    file_row = db.query(File).filter(File.id == file_id).first()

    if not file_row:
        raise HTTPException(status_code=404, detail="File not found.")

    if file_row.entity_type == "trip":
        trip_id = file_row.entity_id
    elif file_row.entity_type == "trip_stop":
        stop = db.query(TripStop).filter(TripStop.id == file_row.entity_id).first()
        if not stop:
            raise HTTPException(status_code=404, detail="Trip stop not found.")
        trip_id = stop.trip_id
    else:
        raise HTTPException(
            status_code=400, detail="This file cannot be overridden here."
        )

    trip_row = _doc_edit_trip(db, trip_id, current_admin)

    file_service = FileService()
    new_url = file_service.upload(
        photo, f"trips/{trip_id}/overrides/{file_row.document_type.lower()}"
    )

    file_row.file_url = new_url
    file_row.uploaded_by = current_admin.id

    db.commit()
    db.refresh(file_row)

    return {
        "message": "Photo replaced.",
        "file_id": file_row.id,
        "document_type": file_row.document_type,
        "file_url": file_row.file_url,
    }


# =========================
# CHANGE A STORE ON A TRIP IN PROGRESS
#
# The dispatch had a wrong store and the driver has already checked out:
# a coordinator swaps that stop for the right store (one not delivered
# yet), so the driver's app checks in there normally. Same place in the
# route, its shipment numbers move with it. Logged with a reason (Trip
# Bypass log, action "change-store").
# =========================
SHIPMENT_EDIT_RE = re.compile(r"^Shipment number ((?:\d+ -> \d+)(?:, \d+ -> \d+)*)\. ?(.*)$", re.S)
# A number added to the trip (forgotten at dispatch).
SHIPMENT_ADD_RE = re.compile(r"^Shipment number added ((?:\d+)(?:, \d+)*)\. ?(.*)$", re.S)


def shipment_edits(db: Session, trip_id: int) -> list[dict]:
    """The trip's shipment number edits, oldest first, read back from the
    trip log: [{old, new, reason, by, at}]."""
    out = []
    logs = (
        db.query(TripBypassLog)
        .filter(
            TripBypassLog.trip_id == trip_id,
            TripBypassLog.action == "edit",
            TripBypassLog.reason.like("Shipment number %"),
        )
        .order_by(TripBypassLog.created_at.asc(), TripBypassLog.id.asc())
        .all()
    )
    for log in logs:
        added = SHIPMENT_ADD_RE.match(log.reason or "")
        if added:
            by = db.get(User, log.performed_by_user_id)
            for number in added.group(1).split(", "):
                out.append({
                    "old": None,
                    "new": number,
                    "added": True,
                    "reason": added.group(2).strip() or None,
                    "by": _display_name(by) if by else None,
                    "at": utc_to_ph(log.created_at).strftime("%b %d, %Y, %I:%M %p") if log.created_at else None,
                })
            continue
        m = SHIPMENT_EDIT_RE.match(log.reason or "")
        if not m:
            continue
        by = db.get(User, log.performed_by_user_id)
        for pair in m.group(1).split(", "):
            old, new = pair.split(" -> ")
            out.append({
                "old": old,
                "new": new,
                "reason": m.group(2).strip() or None,
                "by": _display_name(by) if by else None,
                "at": utc_to_ph(log.created_at).strftime("%b %d, %Y, %I:%M %p") if log.created_at else None,
            })
    return out


class ShipmentNumbersEdit(BaseModel):
    # The trip's current numbers in the same order (each replaces the one
    # in its place), plus any new ones at the end (a shipment forgotten at
    # dispatch).
    shipment_numbers: list[str]
    reason: str


@router.post("/{trip_id}/shipment-numbers")
def edit_shipment_numbers(
    trip_id: int,
    payload: ShipmentNumbersEdit,
    db: Session = Depends(get_db),
    current_admin=Depends(require_superadmin),
):
    """Superadmin: correct a mistyped shipment number on any trip (Trip
    Dashboard -> View). Only the number changes -- the trip, its stops,
    stores, photos, pay and approval stay as they are. Kept in the trip's
    log with the old and new numbers."""
    from app.models.trip_charge import TripCharge

    trip = db.query(Trip).filter(Trip.id == trip_id).with_for_update().first()
    if not trip:
        raise HTTPException(status_code=404, detail="Trip not found.")
    if trip.status == TripStatus.CANCELLED:
        raise HTTPException(status_code=400, detail="This trip is cancelled.")
    if is_special_trip(trip):
        raise HTTPException(status_code=400, detail="A special trip's ST- code can't be edited.")
    from app.services.closing_period import ensure_trip_open as ensure_month_open

    ensure_month_open(db, trip)
    reason = (payload.reason or "").strip()
    if not reason:
        raise HTTPException(status_code=400, detail="Give a reason for the change.")

    old = _load_shipment_numbers(trip)
    new = [n.strip() for n in payload.shipment_numbers]
    if len(new) < len(old):
        raise HTTPException(
            status_code=400,
            detail=f"This trip has {len(old)} shipment number(s); none can be removed here.",
        )
    if len(new) > MAX_SHIPMENT_NUMBERS:
        raise HTTPException(
            status_code=400,
            detail=f"A trip can have at most {MAX_SHIPMENT_NUMBERS} shipment numbers.",
        )
    bad = _invalid_shipment_number(new)
    if bad is not None:
        raise HTTPException(status_code=400, detail=f'Shipment number "{bad}" must be exactly 8 digits.')
    if len(new) != len(set(new)):
        raise HTTPException(status_code=400, detail="Duplicate shipment numbers entered.")
    if new == old:
        raise HTTPException(status_code=400, detail="No changes to save.")

    changed = [n for n in new if n not in old]
    used = set()
    for other in db.query(Trip.id, Trip.ticket_no, Trip.shipment_numbers).filter(Trip.id != trip.id):
        if CANCELLED_TICKET_MARKER in (other.ticket_no or ""):
            continue
        if other.shipment_numbers:
            try:
                used.update(str(x) for x in json.loads(other.shipment_numbers))
            except Exception:
                pass
        elif other.ticket_no:
            used.add(other.ticket_no)
    taken = next((n for n in changed if n in used), None)
    if taken:
        raise HTTPException(status_code=400, detail=f'Shipment number "{taken}" is already on another trip.')

    renamed = {o: n for o, n in zip(old, new) if o != n}
    added = new[len(old):]
    pairs = _load_shipment_stores(trip)
    if pairs:
        trip.shipment_stores = json.dumps({renamed.get(k, k): v for k, v in pairs.items()})
    trip.shipment_numbers = json.dumps(new)
    trip.ticket_no = ", ".join(new)
    # Shortage / accident charges recorded against the old number.
    for charge in db.query(TripCharge).filter(
        TripCharge.trip_id == trip.id, TripCharge.shipment_no.in_(list(renamed))
    ):
        charge.shipment_no = renamed[charge.shipment_no]

    if renamed:
        db.add(
            TripBypassLog(
                trip_id=trip.id,
                action="edit",
                performed_by_user_id=current_admin.id,
                reason="Shipment number "
                + ", ".join(f"{o} -> {n}" for o, n in renamed.items())
                + f". {reason}",
            )
        )
    if added:
        db.add(
            TripBypassLog(
                trip_id=trip.id,
                action="edit",
                performed_by_user_id=current_admin.id,
                reason=f"Shipment number added {', '.join(added)}. {reason}",
            )
        )
    db.commit()
    return {
        "message": "Shipment number added." if added and not renamed else "Shipment number updated.",
        "ticket_no": trip.ticket_no,
        "shipment_numbers": new,
    }


@router.post("/{trip_id}/change-store")
def change_trip_store(
    trip_id: int,
    old_store_id: int = Body(...),
    new_store_id: int = Body(...),
    reason: str = Body(...),
    db: Session = Depends(get_db),
    # Trip Dashboard -> Active Trips, and Trip Bypass.
    current_admin=Depends(
        require_role_or_module(
            roles=["admin", "superadmin", "coordinator_admin", "coordinator"],
            module_key=["trip_management.trip_dashboard", "trip_management.trip_bypass_actions"],
        )
    ),
):
    reason = (reason or "").strip()
    if not reason:
        raise HTTPException(status_code=400, detail="Say why the store is being changed.")
    trip = db.query(Trip).filter(Trip.id == trip_id).with_for_update().first()
    if not trip:
        raise HTTPException(status_code=404, detail="Trip not found.")
    if trip.status not in (TripStatus.ASSIGNED, TripStatus.ACTIVE):
        raise HTTPException(
            status_code=400,
            detail="Only a trip that's assigned or in progress can have a store changed here. "
            "For a finished trip, use Correction Requests.",
        )
    ensure_trip_unlocked(db, trip, "this trip")

    planned = _load_planned_store_ids(trip)
    if old_store_id not in planned:
        raise HTTPException(status_code=400, detail="That store isn't on this trip.")
    if old_store_id in _delivered_store_ids(db, trip.id):
        raise HTTPException(
            status_code=400,
            detail="That store is already delivered. Use a Correction Request after the trip.",
        )
    at_store_now = (
        db.query(TripStop.id)
        .filter(
            TripStop.trip_id == trip.id,
            TripStop.store_id == old_store_id,
            TripStop.status != StopStatus.DELIVERED,
        )
        .first()
    )
    if at_store_now:
        raise HTTPException(
            status_code=400,
            detail="The driver is checked in at that store right now. Change it after they leave, "
            "or use Trip Bypass.",
        )
    if new_store_id == old_store_id:
        raise HTTPException(status_code=400, detail="Pick a different store.")
    if new_store_id in planned:
        raise HTTPException(status_code=400, detail="That store is already on this trip.")
    old_store = db.get(Store, old_store_id)
    new_store = db.get(Store, new_store_id)
    if not new_store:
        raise HTTPException(status_code=400, detail="Store not found.")

    # Same place in the route.
    new_planned = [new_store_id if sid == old_store_id else sid for sid in planned]
    trip.planned_store_ids = json.dumps(new_planned)
    trip.destination_store_id = new_planned[0] if new_planned else None

    # Its shipment numbers now go to the new store.
    pairs = _load_shipment_stores(trip)
    if pairs:
        trip.shipment_stores = json.dumps(
            {n: [new_store_id if sid == old_store_id else sid for sid in ids] for n, ids in pairs.items()}
        )

    # Rate / customer follow the first stop. If the rate setup can't place
    # the new route, the trip keeps its rate and the coordinator is told.
    note = None
    if new_planned and new_planned[0] != planned[0]:
        stores = {s.id: s for s in db.query(Store).filter(Store.id.in_(new_planned))}
        origin = db.get(Store, trip.origin_store_id) if trip.origin_store_id else None
        vehicle = db.get(VehicleUnit, trip.vehicle_unit_id) if trip.vehicle_unit_id else None
        try:
            plan = plan_trip(
                db,
                [stores[sid] for sid in new_planned if sid in stores],
                origin,
                vehicle,
                utc_to_ph(trip.start_time or trip.created_at or datetime.utcnow()).date(),
            )
            apply_plan(trip, plan)
        except HTTPException as exc:
            note = f"Rate kept from the original trip -- {exc.detail}"

    db.add(
        TripBypassLog(
            trip_id=trip.id,
            action="change-store",
            performed_by_user_id=current_admin.id,
            reason=(
                f"Store changed: {old_store.name if old_store else old_store_id} → {new_store.name}. {reason}"
                + (f" ({note})" if note else "")
            )[:2000],
        )
    )
    db.commit()
    return {
        "message": f"Store changed to {new_store.name}. The driver's app picks it up on its next refresh."
        + (f" Note: {note}" if note else ""),
        "planned_store_ids": new_planned,
        "note": note,
    }


# =========================
# ADD A FORGOTTEN STORE TO A TRIP
#
# The coordinator left a store off the dispatch: the coordinator (or
# whoever dispatched this trip) adds it to the end of the route while
# the trip is assigned or in progress, with its shipment number if it
# has its own. The driver's app checks in there like any other stop.
# Logged with a reason (Trip Bypass log, action "add-store").
# =========================
_ADD_STORE_ROLES = ("admin", "superadmin", "coordinator_admin", "coordinator")


def _can_add_store(db: Session, user, trip) -> bool:
    from app.core.dependencies import has_editable_grant

    if trip.status not in (TripStatus.ASSIGNED, TripStatus.ACTIVE) or trip.is_archived:
        return False
    if _role_of(user) in _ADD_STORE_ROLES:
        return True
    if trip.dispatched_by_user_id and trip.dispatched_by_user_id == user.id:
        return True
    return has_editable_grant(
        db,
        user,
        ["trip_management.trip_dashboard", "trip_management.trip_bypass_actions", "trip_management.trip_assignment"],
    )


class AddStoreIn(BaseModel):
    store_id: int
    # Optional: the shipment number going to this store (8 digits).
    shipment_number: str | None = None
    reason: str


@router.post("/{trip_id}/add-store")
def add_trip_store(
    trip_id: int,
    payload: AddStoreIn,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    reason = (payload.reason or "").strip()
    if not reason:
        raise HTTPException(status_code=400, detail="Say why the store is being added.")
    trip = db.query(Trip).filter(Trip.id == trip_id).with_for_update().first()
    if not trip:
        raise HTTPException(status_code=404, detail="Trip not found.")
    if trip.status not in (TripStatus.ASSIGNED, TripStatus.ACTIVE):
        raise HTTPException(
            status_code=400,
            detail="A store can only be added while the trip is assigned or in progress. "
            "For a finished trip, use Correction Requests.",
        )
    if not _can_add_store(db, current_user, trip):
        raise HTTPException(
            status_code=403,
            detail="Only a coordinator or the one who dispatched this trip can add a store.",
        )
    ensure_trip_unlocked(db, trip, "this trip")

    planned = _load_planned_store_ids(trip)
    if payload.store_id in planned:
        raise HTTPException(status_code=400, detail="That store is already on this trip.")
    if len(planned) >= MAX_PLANNED_STOPS:
        raise HTTPException(
            status_code=400, detail=f"A trip can have at most {MAX_PLANNED_STOPS} stores."
        )
    store = db.get(Store, payload.store_id)
    if not store:
        raise HTTPException(status_code=400, detail="Store not found.")

    # ---- optional shipment number for this store
    number = (payload.shipment_number or "").strip() or None
    numbers = _load_shipment_numbers(trip)
    if number:
        if _invalid_shipment_number([number]) is not None:
            raise HTTPException(status_code=400, detail="The shipment number must be exactly 8 digits.")
        if number in numbers:
            raise HTTPException(status_code=400, detail="That shipment number is already on this trip.")
        if len(numbers) >= MAX_SHIPMENT_NUMBERS:
            raise HTTPException(
                status_code=400, detail=f"A trip can have at most {MAX_SHIPMENT_NUMBERS} shipment numbers."
            )
        for other in db.query(Trip.ticket_no, Trip.shipment_numbers).filter(Trip.id != trip.id):
            if CANCELLED_TICKET_MARKER in (other.ticket_no or ""):
                continue
            used = []
            if other.shipment_numbers:
                try:
                    used = [str(x) for x in json.loads(other.shipment_numbers)]
                except Exception:
                    used = []
            elif other.ticket_no:
                used = [other.ticket_no]
            if number in used:
                raise HTTPException(
                    status_code=400, detail=f'Shipment number "{number}" is already on another trip.'
                )

    new_planned = planned + [store.id]
    trip.planned_store_ids = json.dumps(new_planned)
    if not trip.destination_store_id:
        trip.destination_store_id = new_planned[0]
    if number:
        numbers.append(number)
        trip.shipment_numbers = json.dumps(numbers)
        trip.ticket_no = ", ".join(numbers)
        pairs = _load_shipment_stores(trip) or {}
        pairs[number] = [store.id]
        trip.shipment_stores = json.dumps(pairs)

    db.add(
        TripBypassLog(
            trip_id=trip.id,
            action="add-store",
            performed_by_user_id=current_user.id,
            reason=(
                f"Store added: {store.name} (stop {len(new_planned)})"
                + (f", shipment no. {number}" if number else "")
                + f". {reason}"
            )[:2000],
        )
    )
    db.commit()
    return {
        "message": f"{store.name} added as stop {len(new_planned)}. "
        "The driver's app picks it up on its next refresh.",
        "planned_store_ids": new_planned,
        "ticket_no": trip.ticket_no,
    }


# =========================
# RETURNED TRIP -> COORDINATOR TO FIX
#
# Office returns a trip to Trip Approvals (the coordinator_admin's list).
# The coordinator_admin can hand it to a coordinator to resolve -- e.g.
# get the right document from the driver and upload it -- who marks it
# fixed; it then waits in Trip Approvals again, marked Fixed, for the
# coordinator_admin to approve (-> Office).
# =========================
_APPROVER_ROLES = ("admin", "superadmin", "coordinator_admin")


def _ph(dt):
    return utc_to_ph(dt).strftime("%b %d, %Y %I:%M %p") if dt else None


def _role_of(user) -> str:
    return (getattr(user.role, "value", user.role) or "").lower()


def _can_approve_trips(db: Session, user) -> bool:
    from app.core.dependencies import has_editable_grant

    return _role_of(user) in _APPROVER_ROLES or has_editable_grant(db, user, ["trip_management.trips"])


def _fix_info(db: Session, review) -> dict:
    """Where a returned trip's fix stands, for lists and the review."""
    if not review or not review.resolver_user_id:
        return {"fix_status": None, "resolver_user_id": None, "resolver_name": None,
                "resolver_note": None, "resolver_assigned_at": None, "resolver_assigned_by": None,
                "resolved_at": None, "resolved_note": None}
    resolver = db.get(User, review.resolver_user_id)
    by = db.get(User, review.resolver_assigned_by_user_id) if review.resolver_assigned_by_user_id else None
    return {
        "fix_status": "fixed" if review.resolved_at else "with_coordinator",
        "resolver_user_id": review.resolver_user_id,
        "resolver_name": _display_name(resolver) if resolver else None,
        "resolver_note": review.resolver_note,
        "resolver_assigned_at": _ph(review.resolver_assigned_at),
        "resolver_assigned_by": _display_name(by) if by else None,
        "resolved_at": _ph(review.resolved_at),
        "resolved_note": review.resolved_note,
    }


def _returned_review(db: Session, trip_id: int) -> tuple:
    trip = db.query(Trip).filter(Trip.id == trip_id).first()
    if not trip:
        raise HTTPException(status_code=404, detail="Trip not found.")
    review = db.query(TripFinanceReview).filter(TripFinanceReview.trip_id == trip_id).first()
    if (
        trip.status != TripStatus.PENDING_APPROVAL
        or not review
        or review.status != FinanceReviewStatus.RETURNED
    ):
        raise HTTPException(status_code=400, detail="Only a trip Office returned can be sent to a coordinator.")
    return trip, review


@router.get("/coordinators")
def list_coordinators(
    db: Session = Depends(get_db),
    current_admin=Depends(require_role_or_module(roles=list(_APPROVER_ROLES), module_key="trip_management.trips")),
):
    """Who a returned trip can be handed to: active coordinators (and
    coordinator admins)."""
    users = (
        db.query(User)
        .options(joinedload(User.employee))
        .filter(
            User.is_active.is_(True),
            User.role.in_([UserRole.COORDINATOR, UserRole.COORDINATOR_ADMIN]),
        )
        .all()
    )
    rows = [{"id": u.id, "name": _display_name(u), "role": _role_of(u)} for u in users]
    return sorted(rows, key=lambda r: (r["role"] != "coordinator", r["name"].lower()))


@router.post("/{trip_id}/send-to-coordinator")
def send_to_coordinator(
    trip_id: int,
    coordinator_user_id: int = Body(...),
    note: str = Body(...),
    db: Session = Depends(get_db),
    current_admin=Depends(require_role_or_module(roles=list(_APPROVER_ROLES), module_key="trip_management.trips")),
):
    trip, review = _returned_review(db, trip_id)
    ensure_trip_unlocked(db, trip, "this trip")
    note = (note or "").strip()
    if not note:
        raise HTTPException(status_code=400, detail="Say what the coordinator needs to fix.")
    coordinator = db.query(User).filter(User.id == coordinator_user_id, User.is_active.is_(True)).first()
    if not coordinator or _role_of(coordinator) not in ("coordinator", "coordinator_admin"):
        raise HTTPException(status_code=400, detail="Pick a coordinator.")
    limit = allowed_trip_groups(db, coordinator)
    if trip.id not in visible_trip_ids(db, [trip.id], limit):
        raise HTTPException(
            status_code=400,
            detail=f"{_display_name(coordinator)} can only view {groups_label(limit)} trips. Pick another coordinator.",
        )
    review.resolver_user_id = coordinator.id
    review.resolver_note = note[:1000]
    review.resolver_assigned_by_user_id = current_admin.id
    review.resolver_assigned_at = datetime.utcnow()
    review.resolved_at = None
    review.resolved_note = None
    db.commit()
    return {"message": f"Sent to {_display_name(coordinator)} to fix.", **_fix_info(db, review)}


@router.post("/{trip_id}/take-back")
def take_back_from_coordinator(
    trip_id: int,
    db: Session = Depends(get_db),
    current_admin=Depends(require_role_or_module(roles=list(_APPROVER_ROLES), module_key="trip_management.trips")),
):
    """The coordinator_admin takes a trip back before it's fixed (e.g.
    the coordinator is out) -- it's in their own hands again."""
    _, review = _returned_review(db, trip_id)
    if not review.resolver_user_id or review.resolved_at:
        raise HTTPException(status_code=400, detail="This trip isn't with a coordinator.")
    review.resolver_user_id = None
    review.resolver_note = None
    review.resolver_assigned_by_user_id = None
    review.resolver_assigned_at = None
    db.commit()
    return {"message": "Taken back."}


@router.get("/to-fix")
def trips_to_fix(
    db: Session = Depends(get_db),
    current_user=Depends(require_role_or_module(roles=["admin", "superadmin", "coordinator_admin", "coordinator"], module_key=["trip_management.trips", "trip_management.trip_dashboard"])),
):
    """Returned trips handed to me to fix. A superadmin -- and whoever
    approves trips (coordinator admin, e.g. Aiza) -- sees everyone's, so
    they can fix one for a coordinator who's out."""
    query = (
        scope_trips(
            db.query(TripFinanceReview).join(Trip, Trip.id == TripFinanceReview.trip_id),
            allowed_trip_groups(db, current_user),
        )
        .filter(
            TripFinanceReview.status == FinanceReviewStatus.RETURNED,
            TripFinanceReview.resolver_user_id.isnot(None),
            TripFinanceReview.resolved_at.is_(None),
            Trip.status == TripStatus.PENDING_APPROVAL,
        )
    )
    sees_all = _role_of(current_user) == "superadmin" or _can_approve_trips(db, current_user)
    if not sees_all:
        query = query.filter(TripFinanceReview.resolver_user_id == current_user.id)
    rows = []
    for review in query.order_by(TripFinanceReview.resolver_assigned_at.asc()).all():
        trip = review.trip if hasattr(review, "trip") and review.trip else db.get(Trip, review.trip_id)
        rows.append({
            "id": trip.id,
            "trip_code": trip.trip_code,
            "ticket_no": trip.ticket_no,
            "driver_name": _display_name(trip.driver) if trip.driver else None,
            "start_time": _ph(trip.start_time),
            "return_reason": review.return_reason,
            "returned_at": _ph(review.returned_at),
            # Handed to someone else: fixing it is on their behalf.
            "on_behalf": review.resolver_user_id != current_user.id,
            **_fix_info(db, review),
        })
    # Mine first, then the others'.
    rows.sort(key=lambda r: r["on_behalf"])
    return rows


@router.post("/{trip_id}/mark-fixed")
def mark_trip_fixed(
    trip_id: int,
    note: str = Body("", embed=True),
    db: Session = Depends(get_db),
    current_user=Depends(require_role_or_module(roles=["admin", "superadmin", "coordinator_admin", "coordinator"], module_key=["trip_management.trips", "trip_management.trip_dashboard"])),
):
    """The coordinator is done (corrected document uploaded): back to the
    coordinator_admin's Trip Approvals, marked Fixed."""
    trip, review = _returned_review(db, trip_id)
    if not review.resolver_user_id or review.resolved_at:
        raise HTTPException(status_code=400, detail="This trip isn't waiting on a fix.")
    on_behalf = review.resolver_user_id != current_user.id
    if on_behalf and not (_role_of(current_user) == "superadmin" or _can_approve_trips(db, current_user)):
        raise HTTPException(status_code=403, detail="This trip was handed to someone else.")
    note = (note or "").strip()
    if on_behalf:
        resolver = db.get(User, review.resolver_user_id)
        prefix = f"Fixed by {_display_name(current_user)} for {_display_name(resolver) if resolver else 'the coordinator'}"
        note = f"{prefix}. {note}" if note else prefix
    review.resolved_at = datetime.utcnow()
    review.resolved_note = note[:1000] or None
    db.commit()
    return {"message": "Marked fixed. It's back in Trip Approvals.", **_fix_info(db, review)}


def _doc_edit_trip(db: Session, trip_id: int, user) -> Trip:
    """The trip whose documents `user` may correct: still in Trip
    Approvals (PENDING_APPROVAL), and the user approves trips -- or is the
    coordinator a returned trip was handed to fix."""
    trip_row = db.query(Trip).filter(Trip.id == trip_id).first()
    if not _can_approve_trips(db, user):
        review = db.query(TripFinanceReview).filter(TripFinanceReview.trip_id == trip_id).first()
        if not (review and review.resolver_user_id == user.id and not review.resolved_at):
            raise HTTPException(
                status_code=403,
                detail="You can only change documents on a trip handed to you to fix.",
            )
    if not trip_row or trip_row.status != TripStatus.PENDING_APPROVAL:
        raise HTTPException(
            status_code=400,
            detail=(
                "This trip is already approved, so its photos can't be "
                "changed. Add a remark instead."
            ),
        )
    return trip_row


# The documents a driver uploads, as the driver's app does: Invoice and LM
# can have several pages; the others are one photo (per trip, or per stop).
MULTI_PAGE_DOCS = {"INVOICE_PHOTO": "Invoice", "LM_MANIFEST_PHOTO": "LM"}
SINGLE_TRIP_DOCS = {
    "LM_CHECKOUT_STAMPED_PHOTO": "Stamped LM (checkout)",
    "STAMPED_INVOICE_PHOTO": "Stamped invoice (end of trip)",
}
SINGLE_STOP_DOCS = {"UNLOADING_PHOTO": "Unloading photo", "DELIVERY_PROOF_PHOTO": "Proof of delivery"}
MAX_PAGES = 20


# =========================
# ADD DOCUMENT PAGES / A MISSING PHOTO
#
# Correcting a trip's documents the way the driver uploads them: more
# Invoice or LM pages, or a photo the driver never sent (stamped LM,
# stamped invoice, a stop's unloading / POD photo). Same rules as
# replacing a photo (replace_trip_file).
# =========================
@router.post("/{trip_id}/files")
def add_trip_files(
    trip_id: int,
    document_type: str = Form(...),
    photos: list[UploadFile] = FastAPIFile(...),
    stop_id: int | None = Form(None),
    reason: str | None = Form(None),
    db: Session = Depends(get_db),
    current_admin=Depends(require_role_or_module(roles=["admin", "superadmin", "coordinator_admin", "coordinator"], module_key=["trip_management.trips", "trip_management.trip_dashboard"])),
):
    trip = _doc_edit_trip(db, trip_id, current_admin)
    document_type = (document_type or "").upper()
    if not photos:
        raise HTTPException(status_code=400, detail="Pick at least one photo.")

    if document_type in MULTI_PAGE_DOCS:
        entity_type, entity_id = "trip", trip.id
        existing = (
            db.query(File)
            .filter(File.entity_type == "trip", File.entity_id == trip.id, File.document_type == document_type)
            .count()
        )
        if existing + len(photos) > MAX_PAGES:
            raise HTTPException(status_code=400, detail=f"Up to {MAX_PAGES} pages per document.")
        label = MULTI_PAGE_DOCS[document_type]
    elif document_type in SINGLE_TRIP_DOCS or document_type in SINGLE_STOP_DOCS:
        if len(photos) != 1:
            raise HTTPException(status_code=400, detail="This document is one photo.")
        if document_type in SINGLE_STOP_DOCS:
            stop = (
                db.query(TripStop).filter(TripStop.id == stop_id, TripStop.trip_id == trip.id).first()
                if stop_id
                else None
            )
            if not stop:
                raise HTTPException(status_code=400, detail="Pick the stop this photo belongs to.")
            entity_type, entity_id = "trip_stop", stop.id
            label = SINGLE_STOP_DOCS[document_type]
        else:
            entity_type, entity_id = "trip", trip.id
            label = SINGLE_TRIP_DOCS[document_type]
        if (
            db.query(File.id)
            .filter(File.entity_type == entity_type, File.entity_id == entity_id, File.document_type == document_type)
            .first()
        ):
            raise HTTPException(status_code=400, detail=f"{label} is already there -- replace it instead.")
    else:
        raise HTTPException(status_code=400, detail="Unknown document.")

    file_service = FileService()
    added = []
    for photo in photos:
        url = file_service.upload(photo, f"trips/{trip.id}/overrides/{document_type.lower()}")
        row = File(
            entity_type=entity_type,
            entity_id=entity_id,
            document_type=document_type,
            file_url=url,
            uploaded_by=current_admin.id,
        )
        db.add(row)
        added.append(row)
    db.add(
        TripBypassLog(
            trip_id=trip.id,
            action="add-document",
            performed_by_user_id=current_admin.id,
            reason=(f"Added {len(added)} {label} photo(s)." + (f" {reason.strip()}" if reason and reason.strip() else ""))[:2000],
        )
    )
    db.commit()
    return {
        "message": f"Added {len(added)} {label} {'page' if len(added) == 1 else 'pages'}."
        if document_type in MULTI_PAGE_DOCS
        else f"{label} uploaded.",
        "file_ids": [r.id for r in added],
    }


# =========================
# REMOVE A DOCUMENT PAGE
#
# An extra / wrong Invoice or LM page (e.g. the same page sent twice).
# At least one page of each stays; single photos are replaced, not
# removed. Logged with the removed photo's link so nothing is lost.
# =========================
@router.delete("/files/{file_id}")
def remove_trip_file(
    file_id: int,
    db: Session = Depends(get_db),
    current_admin=Depends(require_role_or_module(roles=["admin", "superadmin", "coordinator_admin", "coordinator"], module_key=["trip_management.trips", "trip_management.trip_dashboard"])),
):
    file_row = db.query(File).filter(File.id == file_id).first()
    if not file_row or file_row.entity_type != "trip":
        raise HTTPException(status_code=404, detail="File not found.")
    if file_row.document_type not in MULTI_PAGE_DOCS:
        raise HTTPException(status_code=400, detail="Only an extra Invoice or LM page can be removed. Replace this photo instead.")
    trip = _doc_edit_trip(db, file_row.entity_id, current_admin)
    pages = (
        db.query(File)
        .filter(File.entity_type == "trip", File.entity_id == trip.id, File.document_type == file_row.document_type)
        .count()
    )
    label = MULTI_PAGE_DOCS[file_row.document_type]
    if pages <= 1:
        raise HTTPException(status_code=400, detail=f"At least one {label} page has to stay. Replace it instead.")
    db.add(
        TripBypassLog(
            trip_id=trip.id,
            action="remove-document",
            performed_by_user_id=current_admin.id,
            reason=f"Removed a {label} page (was {file_row.file_url})."[:2000],
        )
    )
    db.delete(file_row)
    db.commit()
    return {"message": f"{label} page removed."}


# =========================
# ADD A REMARK TO AN APPROVED TRIP
#
# Approved trips' photos are locked (see replace_trip_file above). A
# correction or extra proof is added as a remark instead -- text, an
# image, or both -- so the original photos stay as the driver sent them.
# =========================
@router.post("/{trip_id}/remarks")
def add_trip_remark(
    trip_id: int,
    text: str | None = Form(None),
    image: UploadFile | None = FastAPIFile(None),
    db: Session = Depends(get_db),
    current_admin=Depends(require_role_or_module(roles=["admin", "superadmin", "coordinator_admin"], module_key="trip_management.trips")),
):
    trip = db.query(Trip).filter(Trip.id == trip_id).first()
    if not trip:
        raise HTTPException(status_code=404, detail="Trip not found.")

    text = (text or "").strip() or None
    if not text and image is None:
        raise HTTPException(
            status_code=400, detail="Add a remark, an image, or both."
        )
    if image is not None and not (image.content_type or "").startswith("image/"):
        raise HTTPException(status_code=400, detail="Only image files can be attached.")

    image_url = None
    if image is not None:
        image_url = FileService().upload(image, f"trips/{trip_id}/remarks")

    remark = TripRemark(
        trip_id=trip.id,
        text=text,
        image_url=image_url,
        created_by_user_id=current_admin.id,
    )
    db.add(remark)
    db.commit()

    return {"message": "Remark added.", "id": remark.id}


@router.get("/completed")
def get_completed_trips(
    cutoff: str | None = Query(None),
    date_from: str | None = Query(None),
    date_to: str | None = Query(None),
    db: Session = Depends(get_db),
    current_admin=Depends(require_role_or_module(roles=["admin", "superadmin", "coordinator_admin"], module_key="trip_management.trips")),
):
    query = (
        scope_trips(db.query(Trip), allowed_trip_groups(db, current_admin))
        .options(joinedload(Trip.driver))
        .filter(
            Trip.status == TripStatus.COMPLETED,
            Trip.is_archived.is_(False),
        )
    )
    trips = (
        filter_trip_dates(query, cutoff, date_from, date_to)
        .order_by(Trip.end_time.desc())
        .all()
    )

    # A trip only becomes COMPLETED when Finance approves it (see
    # app/api/finance/trips.py) -- who approved it and when.
    trip_ids = [trip.id for trip in trips]
    manual_ids = _manual_entry_trip_ids(db, trip_ids)
    finance_reviews = (
        {
            review.trip_id: review
            for review in db.query(TripFinanceReview)
            .options(
                joinedload(TripFinanceReview.finance_reviewer).joinedload(
                    User.employee
                )
            )
            .filter(TripFinanceReview.trip_id.in_(trip_ids))
            .all()
        }
        if trip_ids
        else {}
    )

    planned_by_trip = {trip.id: _load_planned_store_ids(trip) for trip in trips}
    all_store_ids = {sid for ids in planned_by_trip.values() for sid in ids}
    store_names = (
        {
            store.id: store.name
            for store in db.query(Store).filter(Store.id.in_(all_store_ids)).all()
        }
        if all_store_ids
        else {}
    )

    def finance_info(trip_id):
        review = finance_reviews.get(trip_id)
        if not review or review.status != FinanceReviewStatus.APPROVED:
            return {"status_label": "Completed"}
        return {
            "status_label": "Approved by Finance",
            "finance_approved_by": (
                _display_name(review.finance_reviewer)
                if review.finance_reviewer
                else None
            ),
            "finance_approved_at": (
                utc_to_ph(review.approved_at).strftime("%Y-%m-%d %I:%M %p")
                if review.approved_at
                else None
            ),
        }

    return [
        {
            "id": trip.id,
            "trip_code": trip.trip_code,
            "ticket_no": trip.ticket_no,
            "trip_code": trip.trip_code,
            "status": trip.status.value,
            "start_time": utc_to_ph(trip.start_time).strftime("%Y-%m-%d %I:%M:%S %p"),
            "end_time": (
                utc_to_ph(trip.end_time).strftime("%Y-%m-%d %I:%M:%S %p")
                if trip.end_time
                else None
            ),
            "stops_count": db.query(TripStop)
                .filter(TripStop.trip_id == trip.id)
                .count(),
            "username": trip.driver.username,
            "stores": [
                store_names.get(sid, f"Store #{sid}")
                for sid in planned_by_trip[trip.id]
            ],
            "is_manual_entry": trip.id in manual_ids,
            **finance_info(trip.id),
        }
        for trip in trips
    ]


# =========================
# ARCHIVE (soft delete)
#
# Hides a trip from get_pending_trips()/get_completed_trips() above
# without deleting the row (or its stops/GPS logs/files) -- an
# alternative to manually deleting from the database to clean up a long
# pending/completed-trips list. Reversible in the database if ever
# needed. Trip Approvals -> "Show archived" lists them and Restore
# (unarchive_trip below) puts one back.
# =========================
ARCHIVABLE_STATUSES = [TripStatus.PENDING_APPROVAL, TripStatus.COMPLETED]


@router.post("/{trip_id}/archive")
def archive_trip(
    trip_id: int,
    db: Session = Depends(get_db),
    current_admin=Depends(require_role_or_module(roles=["admin", "superadmin", "coordinator_admin"], module_key="trip_management.trips")),
):
    trip_row = db.query(Trip).filter(Trip.id == trip_id).first()

    if not trip_row:
        raise HTTPException(status_code=404, detail="Trip not found.")
    ensure_trip_unlocked(db, trip_row, "this trip")

    if trip_row.status not in ARCHIVABLE_STATUSES:
        raise HTTPException(
            status_code=400,
            detail="Only pending or completed trips can be archived.",
        )

    if trip_row.is_archived:
        raise HTTPException(status_code=400, detail="Trip is already archived.")

    trip_row.is_archived = True
    trip_row.archived_at = datetime.utcnow()
    trip_row.archived_by_user_id = current_admin.id

    db.commit()

    return {"message": "Trip archived.", "trip_id": trip_row.id}


@router.get("/archived")
def get_archived_trips(
    db: Session = Depends(get_db),
    current_admin=Depends(require_role_or_module(roles=["admin", "superadmin", "coordinator_admin"], module_key="trip_management.trips")),
):
    """Trip Approvals -> Show archived: every archived trip, newest
    archive first, with who archived it."""

    def fmt(dt):
        return utc_to_ph(dt).strftime("%Y-%m-%d %I:%M %p") if dt else None

    trips = (
        scope_trips(db.query(Trip), allowed_trip_groups(db, current_admin))
        .options(joinedload(Trip.driver))
        .filter(Trip.is_archived.is_(True))
        .order_by(Trip.archived_at.desc(), Trip.id.desc())
        .all()
    )
    by_ids = {t.archived_by_user_id for t in trips if t.archived_by_user_id}
    archivers = {u.id: u for u in db.query(User).filter(User.id.in_(by_ids)).all()} if by_ids else {}
    helpers_by_trip = trip_helpers(db, [t.id for t in trips])
    planned_by_trip = {t.id: _load_planned_store_ids(t) for t in trips}
    all_store_ids = {sid for ids in planned_by_trip.values() for sid in ids}
    store_names = (
        {s.id: s.name for s in db.query(Store).filter(Store.id.in_(all_store_ids)).all()}
        if all_store_ids
        else {}
    )
    return [
        {
            "id": t.id,
            "trip_code": t.trip_code,
            "ticket_no": t.ticket_no,
            "driver_name": _display_name(t.driver) if t.driver else None,
            "status": getattr(t.status, "value", t.status),
            "start_time": fmt(t.start_time),
            "stores": [store_names.get(sid, f"Store #{sid}") for sid in planned_by_trip[t.id]],
            "helpers": helpers_by_trip.get(t.id, []),
            "archived_at": fmt(t.archived_at),
            "archived_by": _display_name(archivers[t.archived_by_user_id])
            if t.archived_by_user_id in archivers
            else None,
        }
        for t in trips
    ]


@router.post("/{trip_id}/unarchive")
def unarchive_trip(
    trip_id: int,
    db: Session = Depends(get_db),
    current_admin=Depends(require_role_or_module(roles=["admin", "superadmin", "coordinator_admin"], module_key="trip_management.trips")),
):
    """Restore an archived trip: it shows in Trip Approvals (and every
    other list) again, in the status it had. Logged on the trip."""
    trip_row = db.query(Trip).filter(Trip.id == trip_id).first()
    if not trip_row:
        raise HTTPException(status_code=404, detail="Trip not found.")
    if not trip_row.is_archived:
        raise HTTPException(status_code=400, detail="This trip isn't archived.")
    ensure_trip_unlocked(db, trip_row, "this trip")
    trip_row.is_archived = False
    trip_row.archived_at = None
    trip_row.archived_by_user_id = None
    db.add(
        TripBypassLog(
            trip_id=trip_row.id,
            action="unarchive",
            performed_by_user_id=current_admin.id,
            reason="Restored from the archive.",
        )
    )
    db.commit()
    return {"message": "Trip restored.", "trip_id": trip_row.id}


@router.post("/{trip_id}/track-location")
def track_location(
    trip_id: int,
    payload: trip.LocationRequest,
    db: Session = Depends(get_db),
    current_user=Depends(get_current_user),
):

    gps_log = GPSLog(
        trip_id=trip_id,
        action_type=GPSActionType.TRACK,
        actual_lat=payload.lat,
        actual_long=payload.long,
    )

    db.add(gps_log)
    db.commit()


# =========================
# HUB ALERTS (coordinator_admin / superadmin / admin)
#
# Surfaces trips that were started away from any hub's GPS range. The
# underlying event is already recorded at the moment a trip starts --
# see checkout_trip() in app/api/driver/trips.py, which sets
# Trip.started_outside_hub_range and inserts a
# Notification(type="STARTED_OUTSIDE_HUB_RANGE") row when that happens.
# These two endpoints just let trip managers list and acknowledge those
# rows, instead of only seeing the passive "⚠ Outside Hub" badge on the
# Active Trips Monitoring page.
# =========================
@router.get("/hub-alerts")
def get_hub_alerts(
    db: Session = Depends(get_db),
    current_admin=Depends(require_role_or_module(roles=["admin", "superadmin", "coordinator_admin"], module_key="trip_management.trips")),
):
    """Pending (not yet acknowledged) "started outside hub range" alerts,
    newest first. The frontend polls this on an interval to drive a
    notification badge/toast for coordinator_admin and superadmin."""

    alerts = (
        db.query(Notification)
        .filter(
            Notification.type == "STARTED_OUTSIDE_HUB_RANGE",
            Notification.status == "PENDING",
        )
        .order_by(Notification.created_at.desc())
        .all()
    )
    allowed = allowed_trip_groups(db, current_admin)
    if allowed is not None:
        seen = visible_trip_ids(db, [a.trip_id for a in alerts], allowed)
        alerts = [a for a in alerts if a.trip_id in seen]

    # Notification has no ORM relationships to Trip/User (see
    # app/models/notification.py), so trip/driver details are looked up
    # in one batch query each rather than per-row, to avoid N+1 queries.
    trip_ids = [a.trip_id for a in alerts if a.trip_id]
    trips_by_id = {
        t.id: t
        for t in db.query(Trip).filter(Trip.id.in_(trip_ids)).all()
    }

    return [
        {
            "id": alert.id,
            "trip_id": alert.trip_id,
            "driver_id": alert.driver_id,
            "message": alert.message,
            "ticket_no": (
                trips_by_id[alert.trip_id].ticket_no
                if alert.trip_id in trips_by_id
                else None
            ),
            "created_at": (
                utc_to_ph(alert.created_at).strftime("%Y-%m-%d %I:%M:%S %p")
                if alert.created_at
                else None
            ),
        }
        for alert in alerts
    ]


@router.post("/hub-alerts/{notification_id}/acknowledge")
def acknowledge_hub_alert(
    notification_id: int,
    db: Session = Depends(get_db),
    current_admin=Depends(require_role_or_module(roles=["admin", "superadmin", "coordinator_admin"], module_key="trip_management.trips")),
):
    """Dismisses one hub alert once a trip manager has seen/handled it,
    so it stops showing up in get_hub_alerts() and the notification
    badge count."""

    alert = (
        db.query(Notification)
        .filter(
            Notification.id == notification_id,
            Notification.type == "STARTED_OUTSIDE_HUB_RANGE",
        )
        .first()
    )

    if not alert:
        raise HTTPException(status_code=404, detail="Alert not found.")

    alert.status = "ACKNOWLEDGED"
    alert.reviewed_by_admin_id = current_admin.id
    alert.reviewed_at = datetime.utcnow()

    db.commit()

    return {"message": "Alert acknowledged."}

    return {"message": "Location tracked"}


def _truck_type_fields(trip) -> dict:
    """The trip unit's truck type (e.g. 10wwv, 6W Dropside) -- a column and
    filter on the Trip Management Dashboard."""
    truck = trip.vehicle_unit.truck_type if trip.vehicle_unit else None
    return {
        "truck_type_id": truck.id if truck else None,
        "truck_type": truck.name if truck else None,
    }
