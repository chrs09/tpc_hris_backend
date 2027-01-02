# app/api/admin/trip_manual_entries.py
#
# "Trip Manual Entries" -- superadmin records a whole trip that really
# happened but never made it through the driver's phone (e.g. the server
# was down that day). Unlike Trip Bypass, which walks an existing trip
# through each step, this creates the finished trip in one go: every
# assigned store delivered, no GPS/geofence checks, straight into the
# normal approval flow (Trip Approvals -> Office -> Finance -> payroll).
#
# Superadmin and coordinator_admin can enter trips. A coordinator_admin's
# entry waits in PENDING_MANUAL_APPROVAL until a superadmin approves it
# (then PENDING_APPROVAL) or rejects it (CANCELLED); a superadmin's own
# entry goes straight to PENDING_APPROVAL.

import json
from datetime import datetime, timedelta

from fastapi import APIRouter, Body, Depends, HTTPException, Request
from sqlalchemy.orm import Session, joinedload

from app.services import closing_period as P
from app.services.payroll_lock import ensure_trip_unlocked, ensure_unlocked
from app.core.database import get_db
from app.core.dependencies import require_role_or_module, require_superadmin
from app.models.employees import Employee
from app.models.files import File as FileModel
from app.models.stores import Store
from app.models.trip_bypass_log import TripBypassLog
from app.models.trip_helper import TripHelper
from app.models.trip_stops import StopStatus, TripStop
from app.models.TripRate import TripRateProfile
from app.models.trips import Trip, TripStatus
from app.models.user import User, UserRole
from app.models.vehicle_unit import VehicleUnit
from app.services.file_service import FileService
from app.utils.timezone import ph_to_utc, utc_to_ph
from app.services.customer_tiers import plan_trip
from app.services.trip_rates import category_label
from app.services.user_roles import can_be_helper, driver_user_condition, is_relief_driver
from app.services.hub_scope import (
    allowed_trip_groups,
    can_pick_helper,
    ensure_driver,
    guard_trip_scope,
    in_groups,
    visible_trip_ids,
)
from app.utils.user_display import display_name
from app.api.admin.trips import CANCELLED_TICKET_MARKER
from app.api.driver.trips import (
    MAX_PLANNED_STOPS,
    MAX_SHIPMENT_NUMBERS,
    _generate_special_trip_code,
    _generate_trip_code,
    _invalid_shipment_number,
    _load_planned_store_ids,
    _parse_shipment_stores,
    shipments_for_store,
)

router = APIRouter(
    prefix="/admin/trip-manual-entries",
    tags=["Trip Manual Entries"],
    dependencies=[Depends(guard_trip_scope)],
)

MANUAL_ENTRY_ACTION = "manual-entry"

# Who may open the page and enter trips. Only superadmin approves.
_require_entry_access = require_role_or_module(
    roles=["coordinator_admin"], module_key="trip_management.trip_manual_entries"
)


def _is_superadmin(user: User) -> bool:
    role = user.role.value if hasattr(user.role, "value") else str(user.role)
    return role.lower() == "superadmin"


def _parse_ph_time(value: str | None, label: str, required: bool = True):
    if value is None or not str(value).strip():
        if required:
            raise HTTPException(status_code=400, detail=f"{label} is required.")
        return None
    try:
        parsed = datetime.fromisoformat(str(value).strip())
    except ValueError:
        raise HTTPException(status_code=400, detail=f"Invalid {label.lower()}.")
    when = ph_to_utc(parsed)
    if when > datetime.utcnow() + timedelta(minutes=5):
        raise HTTPException(
            status_code=400, detail=f"{label} can't be in the future."
        )
    return when


def _json_list(value, label: str) -> list:
    if value in (None, ""):
        return []
    try:
        data = json.loads(value)
    except (TypeError, ValueError):
        raise HTTPException(status_code=400, detail=f"Invalid {label} format.")
    if not isinstance(data, list):
        raise HTTPException(status_code=400, detail=f"Invalid {label} format.")
    return data


def _fmt(dt):
    return utc_to_ph(dt).strftime("%Y-%m-%d %I:%M %p") if dt else None


@router.get("/options")
def get_manual_entry_options(
    db: Session = Depends(get_db),
    current_user: User = Depends(_require_entry_access),
):
    """Every driver, vehicle and helper -- including ones busy on a trip
    right now, since the trip being entered already happened."""
    drivers = (
        db.query(User)
        .options(joinedload(User.employee))
        .filter(driver_user_condition())
        .order_by(User.username.asc())
        .all()
    )
    vehicles = (
        db.query(VehicleUnit)
        .filter(VehicleUnit.is_active.is_(True))
        .order_by(VehicleUnit.unit_code.asc())
        .all()
    )
    helpers = (
        db.query(Employee)
        .filter(Employee.position.ilike("helper"))
        .order_by(Employee.first_name.asc())
        .all()
    )
    allowed = allowed_trip_groups(db, current_user)  # CDC / CPDC only
    drivers = [d for d in drivers if in_groups(d.employee, allowed)]
    helpers = [h for h in helpers if can_pick_helper(h, allowed)]
    return {
        "drivers": [
            {
                "id": d.id,
                "label": (
                    f"{d.employee.first_name} {d.employee.last_name} ({d.username})"
                    + (" · Helper" if is_relief_driver(d) else "")
                    if d.employee
                    else d.username
                ),
                "is_active": bool(d.is_active),
                # The screen hides the driver from the helper list.
                "employee_id": d.employee_id,
                "is_relief_driver": is_relief_driver(d),
            }
            for d in drivers
        ],
        "vehicles": [
            {
                "id": v.id,
                "label": " - ".join(
                    dict.fromkeys(filter(None, [v.unit_code, v.plate_number]))
                ),
            }
            for v in vehicles
        ],
        "helpers": [
            {"id": h.id, "label": f"{h.first_name} {h.last_name}"} for h in helpers
        ]
        # Driver as Helper (rare): drivers too, tagged, after the helpers.
        + [
            {
                "id": d.employee.id,
                "label": f"{d.employee.first_name} {d.employee.last_name} · Driver",
                "is_driver": True,
            }
            for d in drivers
            if d.employee and not is_relief_driver(d) and d.is_active
        ],
    }


@router.get("")
def list_manual_entries(
    db: Session = Depends(get_db),
    current_user: User = Depends(_require_entry_access),
):
    """Trips recorded on this page, newest first."""
    logs = (
        db.query(TripBypassLog)
        .filter(TripBypassLog.action == MANUAL_ENTRY_ACTION)
        .order_by(TripBypassLog.created_at.desc())
    )
    allowed = allowed_trip_groups(db, current_user)
    if allowed is None:
        logs = logs.limit(200).all()
    else:
        logs = logs.all()
        seen = visible_trip_ids(db, [log.trip_id for log in logs], allowed)
        logs = [log for log in logs if log.trip_id in seen][:200]
    if not logs:
        return []

    trips = {
        t.id: t
        for t in db.query(Trip)
        .options(joinedload(Trip.driver).joinedload(User.employee))
        .filter(Trip.id.in_([log.trip_id for log in logs]))
        .all()
    }
    # Approve/reject decisions per trip (latest wins).
    decisions = {}
    for d in (
        db.query(TripBypassLog)
        .filter(
            TripBypassLog.trip_id.in_([log.trip_id for log in logs]),
            TripBypassLog.action.in_(
                [f"{MANUAL_ENTRY_ACTION}-approved", f"{MANUAL_ENTRY_ACTION}-rejected"]
            ),
        )
        .order_by(TripBypassLog.created_at.asc())
    ):
        decisions[d.trip_id] = d

    user_ids = {log.performed_by_user_id for log in logs} | {
        d.performed_by_user_id for d in decisions.values()
    }
    creators = {
        u.id: u
        for u in db.query(User)
        .options(joinedload(User.employee))
        .filter(User.id.in_(user_ids))
        .all()
    }
    store_ids = {
        sid for t in trips.values() for sid in _load_planned_store_ids(t)
    }
    store_names = (
        {
            s.id: s.name
            for s in db.query(Store).filter(Store.id.in_(store_ids)).all()
        }
        if store_ids
        else {}
    )

    result = []
    for log in logs:
        trip = trips.get(log.trip_id)
        if not trip:
            continue
        creator = creators.get(log.performed_by_user_id)
        result.append(
            {
                "trip_id": trip.id,
                "trip_code": trip.trip_code,
                "ticket_no": trip.ticket_no,
                "driver_name": display_name(trip.driver) if trip.driver else None,
                "stores": [
                    store_names.get(sid, f"Store #{sid}")
                    for sid in _load_planned_store_ids(trip)
                ],
                "start_time": _fmt(trip.start_time),
                "end_time": _fmt(trip.end_time),
                "status": trip.status.value
                if hasattr(trip.status, "value")
                else trip.status,
                "reason": log.reason,
                "entered_by": display_name(creator) if creator else None,
                "entered_at": _fmt(log.created_at),
                "awaiting_approval": (
                    trip.status == TripStatus.PENDING_MANUAL_APPROVAL
                ),
                "decision": (
                    {
                        "approved": decision.action.endswith("-approved"),
                        "by": (
                            display_name(creators[decision.performed_by_user_id])
                            if decision.performed_by_user_id in creators
                            else None
                        ),
                        "at": _fmt(decision.created_at),
                        "reason": decision.reason,
                    }
                    if (decision := decisions.get(trip.id))
                    else None
                ),
            }
        )
    return result


@router.post("")
async def create_manual_entry(
    request: Request,
    db: Session = Depends(get_db),
    current_user: User = Depends(_require_entry_access),
):
    """Multipart form:
    driver_id, vehicle_unit_id, origin_store_id, reason (required)
    shipment_numbers: JSON list of 8-digit numbers
    shipment_stores: JSON {"<shipment no>": [<store id>, ...]} (2+ stores)
    is_special: "true" for a special trip -- no shipment numbers; it gets
      an "ST-########" code instead (same as Dispatch -> Special Trip)
    stops: JSON list in visiting order, each {store_id, arrived_at?,
      delivered_at?} (PH local "YYYY-MM-DDTHH:MM"; missing times are
      spread evenly between start and end)
    helper_ids: JSON list (optional)
    start_time, end_time: PH local date/time of Checkout and Checkin
    odometer_reading (optional)
    Photos (all optional): invoice_photo, lm_photo,
    lm_checkout_stamped_photo, stamped_invoice_photo (check-in LM), and
    pod_photo_<store_id> per store."""
    form = await request.form()

    reason = (form.get("reason") or "").strip()
    if not reason:
        raise HTTPException(status_code=400, detail="A reason is required.")

    # ---- driver
    try:
        driver_id = int(form.get("driver_id"))
        vehicle_unit_id = int(form.get("vehicle_unit_id"))
        origin_store_id = int(form.get("origin_store_id"))
    except (TypeError, ValueError):
        raise HTTPException(
            status_code=400, detail="Driver, vehicle and origin hub are required."
        )

    driver = (
        db.query(User)
        .filter(User.id == driver_id, driver_user_condition())
        .first()
    )
    if not driver:
        raise HTTPException(status_code=400, detail="Selected driver not found.")
    ensure_driver(db, current_user, driver)

    vehicle = db.query(VehicleUnit).filter(VehicleUnit.id == vehicle_unit_id).first()
    if not vehicle:
        raise HTTPException(status_code=400, detail="Selected vehicle not found.")

    origin = db.query(Store).filter(Store.id == origin_store_id).first()
    # Any location: hub, supplier (pick-up) or customer (e.g. returns).
    if not origin:
        raise HTTPException(status_code=400, detail="Pick a start point.")

    # ---- times
    start_time = _parse_ph_time(form.get("start_time"), "Start (Checkout) time")
    end_time = _parse_ph_time(form.get("end_time"), "End (Checkin) time")
    if end_time <= start_time:
        raise HTTPException(
            status_code=400, detail="End (Checkin) time must be after the start time."
        )

    # No overlap with the same driver's other trips -- two trips at once
    # for one driver is almost always a typing mistake. Exemptions:
    # - the other trip is still in progress in the app: always allowed
    #   (noted on the entry);
    # - the other trip is finished but really was still open then (e.g.
    #   deliveries done Nov 14, checked in at the hub Nov 16, special trip
    #   on Nov 15): allow_overlap + overlap_reason lets it through.
    # Either way the note goes into the entry's reason, which the
    # approving superadmin and Trip Document see.
    other_trips = (
        db.query(Trip)
        .filter(
            Trip.driver_id == driver.id,
            Trip.start_time.isnot(None),
            Trip.status.notin_([TripStatus.ASSIGNED, TripStatus.CANCELLED]),
        )
        .all()
    )
    overlapping = [
        other
        for other in other_trips
        if other.start_time < end_time and start_time < (other.end_time or datetime.utcnow())
    ]
    # A trip the driver still has open in the app (not checked in yet)
    # never blocks a manual entry / special trip -- the driver may well
    # have done this one while that trip stays open. Noted on the entry.
    in_progress = [o for o in overlapping if o.end_time is None or o.status == TripStatus.ACTIVE]
    overlaps = [o for o in overlapping if o not in in_progress]
    if in_progress:
        reason = (
            f"{reason} | Driver had trip "
            + ", ".join(
                f"{o.trip_code or o.id} (started {_fmt(o.start_time)})" for o in in_progress
            )
            + " in progress in the app"
        )[:1000]
    if overlaps:
        allow_overlap = str(form.get("allow_overlap") or "").lower() in ("true", "1", "yes")
        overlap_reason = (form.get("overlap_reason") or "").strip()
        described = "; ".join(
            f"{other.trip_code or other.id} ({_fmt(other.start_time)} to "
            f"{_fmt(other.end_time) or 'still in progress'})"
            for other in overlaps
        )
        if not allow_overlap:
            # 409 so the form knows to offer the exemption.
            raise HTTPException(
                status_code=409,
                detail=(
                    f"This overlaps the driver's trip {described}. If both trips "
                    "really happened (e.g. the driver checked in late on that trip), "
                    "tick Allow overlap and say why."
                ),
            )
        if len(overlap_reason) < 5:
            raise HTTPException(
                status_code=400, detail="Say why this trip overlaps the driver's other trip."
            )
        reason = f"{reason} | Overlaps {described}: {overlap_reason}"[:1000]

    # ---- shipment numbers (a special trip gets an ST- code instead)
    is_special = str(form.get("is_special") or "").lower() in ("true", "1", "yes")
    special_code = _generate_special_trip_code(db) if is_special else None
    shipment_numbers = (
        [special_code]
        if special_code
        else [
            str(n).strip()
            for n in _json_list(form.get("shipment_numbers"), "shipment number")
            if str(n).strip()
        ]
    )
    if not shipment_numbers:
        raise HTTPException(status_code=400, detail="At least one shipment number is required.")
    if len(shipment_numbers) != len(set(shipment_numbers)):
        raise HTTPException(status_code=400, detail="Duplicate shipment numbers entered.")
    if len(shipment_numbers) > MAX_SHIPMENT_NUMBERS:
        raise HTTPException(
            status_code=400,
            detail=f"Maximum of {MAX_SHIPMENT_NUMBERS} shipment numbers allowed.",
        )
    bad = None if special_code else _invalid_shipment_number(shipment_numbers)
    if bad:
        raise HTTPException(
            status_code=400, detail=f'Shipment number "{bad}" must be exactly 8 digits.'
        )
    used = set()
    for other in db.query(Trip.ticket_no, Trip.shipment_numbers).all():
        if CANCELLED_TICKET_MARKER in (other.ticket_no or ""):
            continue
        if other.shipment_numbers:
            try:
                used.update(json.loads(other.shipment_numbers))
            except (TypeError, ValueError):
                pass
        elif other.ticket_no:
            used.add(other.ticket_no)
    duplicate = next((n for n in shipment_numbers if n in used), None)
    if duplicate:
        raise HTTPException(
            status_code=400, detail=f'Shipment number "{duplicate}" already exists.'
        )

    # ---- stops
    raw_stops = _json_list(form.get("stops"), "stores")
    if not raw_stops:
        raise HTTPException(status_code=400, detail="Select at least one destination store.")
    if len(raw_stops) > MAX_PLANNED_STOPS:
        raise HTTPException(
            status_code=400,
            detail=f"Maximum of {MAX_PLANNED_STOPS} destination stores allowed.",
        )
    try:
        store_ids = [int(s["store_id"]) for s in raw_stops]
    except (TypeError, KeyError, ValueError):
        raise HTTPException(status_code=400, detail="Invalid stores format.")
    if len(store_ids) != len(set(store_ids)):
        raise HTTPException(status_code=400, detail="Duplicate stores selected.")
    stores_by_id = {
        s.id: s for s in db.query(Store).filter(Store.id.in_(store_ids)).all()
    }
    for sid in store_ids:
        if sid not in stores_by_id:
            raise HTTPException(status_code=400, detail=f"Store {sid} not found.")
    # A special trip's code isn't paired to one store (shown at every stop).
    shipment_store_map = (
        {}
        if special_code
        else _parse_shipment_stores(form.get("shipment_stores"), shipment_numbers, store_ids)
    )

    primary = stores_by_id[store_ids[0]]
    # Customer Chart: customer + tier of the first stop, and the category /
    # lane rate that pays it (app/services/customer_tiers.py).
    plan = plan_trip(
        db,
        [stores_by_id[sid] for sid in store_ids],
        origin,
        vehicle,
        utc_to_ph(start_time).date(),
    )
    rate_profile = plan.profile

    # Per-stop times: entered ones are used; missing ones are spread
    # evenly across the trip so the timeline stays in order.
    count = len(raw_stops)
    span = end_time - start_time
    stop_times = []
    previous = start_time
    for index, raw in enumerate(raw_stops):
        name = stores_by_id[store_ids[index]].name
        default_arrived = start_time + span * (2 * index + 1) / (2 * count + 1)
        default_delivered = start_time + span * (2 * index + 2) / (2 * count + 1)
        arrived = (
            _parse_ph_time(raw.get("arrived_at"), f"Arrival time at {name}", required=False)
            or default_arrived
        )
        delivered = (
            _parse_ph_time(raw.get("delivered_at"), f"Delivered time at {name}", required=False)
            or max(default_delivered, arrived)
        )
        if not (previous <= arrived <= delivered <= end_time):
            raise HTTPException(
                status_code=400,
                detail=(
                    f"Times at {name} are out of order -- each store's arrival "
                    "and delivery must fall between the previous store and "
                    "the Checkin time."
                ),
            )
        stop_times.append((arrived, delivered))
        previous = delivered

    # ---- helpers (no availability lock -- this trip is already over)
    helper_ids = []
    for hid in _json_list(form.get("helper_ids"), "helper"):
        try:
            helper_ids.append(int(hid))
        except (TypeError, ValueError):
            raise HTTPException(status_code=400, detail="Invalid helper format.")
    if driver.employee_id and driver.employee_id in helper_ids:
        raise HTTPException(
            status_code=400,
            detail="The driver can't also be a helper on the same trip.",
        )
    if len(helper_ids) != len(set(helper_ids)):
        raise HTTPException(status_code=400, detail="Duplicate helpers selected.")
    if len(helper_ids) > 3:
        raise HTTPException(status_code=400, detail="Maximum of 3 helpers allowed.")
    for hid in helper_ids:
        helper = db.query(Employee).filter(Employee.id == hid).first()
        if not can_be_helper(db, helper):
            raise HTTPException(status_code=400, detail=f"Helper {hid} not found.")

    # ---- payroll lock: no new trips in a locked cutoff
    trip_day = (start_time + timedelta(hours=8)).date()
    P.ensure_open(db, trip_day, "a trip")
    ensure_unlocked(db, driver.employee_id, trip_day, "trips on this date")
    for hid in helper_ids:
        ensure_unlocked(db, hid, trip_day, "trips on this date")

    try:
        odometer = int(form.get("odometer_reading") or 0)
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid odometer reading.")

    # ---- create
    trip = Trip(
        driver_id=driver.id,
        origin_store_id=origin.id,
        vehicle_unit_id=vehicle.id,
        destination_store_id=primary.id,
        planned_store_ids=json.dumps(store_ids),
        trip_rate_profile_id=rate_profile.id if rate_profile else None,
        customer_id=plan.customer_id,
        customer_tier_id=plan.tier.id if plan.tier else None,
        ticket_no=", ".join(shipment_numbers),
        shipment_numbers=json.dumps(shipment_numbers),
        shipment_stores=json.dumps(shipment_store_map),
        # A coordinator_admin's entry waits for a superadmin first.
        status=(
            TripStatus.PENDING_APPROVAL
            if _is_superadmin(current_user)
            else TripStatus.PENDING_MANUAL_APPROVAL
        ),
        current_step="CHECKIN",
        start_time=start_time,
        end_time=end_time,
        created_at=start_time,
        odometer_reading=odometer,
        dispatched_by_user_id=current_user.id,
    )
    db.add(trip)
    db.flush()
    trip.trip_code = special_code or _generate_trip_code(db, start_time)

    for hid in helper_ids:
        db.add(TripHelper(trip_id=trip.id, helper_id=hid))

    stops = []
    for sid, (arrived, delivered) in zip(store_ids, stop_times):
        stop = TripStop(
            trip_id=trip.id,
            store_id=sid,
            status=StopStatus.DELIVERED,
            check_in_time=arrived,
            check_out_time=delivered,
            requires_review=False,
        )
        db.add(stop)
        stops.append(stop)
    db.flush()

    # ---- photos (optional)
    file_service = FileService()

    def attach(field, uploader, entity_type, entity_id, document_type, *args):
        upload = form.get(field)
        if upload is None or not getattr(upload, "filename", None):
            return
        url = uploader(upload, *args)
        db.add(
            FileModel(
                entity_type=entity_type,
                entity_id=entity_id,
                document_type=document_type,
                file_url=url,
                uploaded_by=current_user.id,
            )
        )

    attach("invoice_photo", file_service.upload_trip_checkout_invoice,
           "trip", trip.id, "INVOICE_PHOTO", trip.id)
    attach("lm_photo", file_service.upload_trip_checkout_lm,
           "trip", trip.id, "LM_MANIFEST_PHOTO", trip.id)
    attach("lm_checkout_stamped_photo", file_service.upload_trip_checkout_lm_stamped,
           "trip", trip.id, "LM_CHECKOUT_STAMPED_PHOTO", trip.id)
    attach("stamped_invoice_photo", file_service.upload_trip_end_photo,
           "trip", trip.id, "STAMPED_INVOICE_PHOTO", trip.id)
    for stop in stops:
        attach(f"pod_photo_{stop.store_id}", file_service.upload_trip_pod_photo,
               "trip_stop", stop.id, "DELIVERY_PROOF_PHOTO", trip.id, stop.id)

    db.add(
        TripBypassLog(
            trip_id=trip.id,
            action=MANUAL_ENTRY_ACTION,
            performed_by_user_id=current_user.id,
            reason=reason,
        )
    )
    if trip.status == TripStatus.PENDING_APPROVAL:
        # A superadmin's own entry: straight to Trip Document.
        _send_to_trip_document(db, trip, current_user.id, f"Manual entry: {reason}"[:1000])
    db.commit()

    return {
        "message": (
            "Trip entered. It's now in Trip Document for office review."
            if trip.status == TripStatus.PENDING_OFFICE_REVIEW
            else "Trip entered. It's waiting for superadmin approval."
        ),
        "trip_id": trip.id,
        "trip_code": trip.trip_code,
        "is_special": bool(special_code),
        "awaiting_approval": trip.status == TripStatus.PENDING_MANUAL_APPROVAL,
    }


def _send_to_trip_document(db: Session, trip: Trip, coordinator_id: int, note: str) -> None:
    """An accepted manual entry skips Trip Approvals (the coordinator is
    the one who entered it) and goes straight to Trip Document -- office
    review -- like a coordinator-approved trip."""
    from app.models.trip_finance_review import FinanceReviewStatus, TripFinanceReview

    now = datetime.utcnow()
    trip.status = TripStatus.PENDING_OFFICE_REVIEW
    review = db.query(TripFinanceReview).filter(TripFinanceReview.trip_id == trip.id).first()
    if review is None:
        review = TripFinanceReview(trip_id=trip.id)
        db.add(review)
    review.coordinator_id = coordinator_id
    review.coordinator_remarks = note
    review.coordinator_settlement_date = now
    review.status = FinanceReviewStatus.OFFICE_REVIEW


def _get_waiting_entry(db: Session, trip_id: int) -> Trip:
    trip = db.query(Trip).filter(Trip.id == trip_id).with_for_update().first()
    if not trip:
        raise HTTPException(status_code=404, detail="Trip not found.")
    if trip.status != TripStatus.PENDING_MANUAL_APPROVAL:
        raise HTTPException(
            status_code=400,
            detail="This manual entry isn't waiting for approval anymore.",
        )
    return trip


@router.post("/{trip_id}/approve")
def approve_manual_entry(
    trip_id: int,
    remarks: str | None = Body(None, embed=True),
    db: Session = Depends(get_db),
    current_user: User = Depends(require_superadmin),
):
    """Superadmin accepts a coordinator_admin's entry -- it goes straight
    to Trip Document (office review); the coordinator who entered it counts
    as the coordinator's approval."""
    trip = _get_waiting_entry(db, trip_id)
    ensure_trip_unlocked(db, trip, "this trip")
    note = "Manual entry approved by superadmin" + (
        f": {remarks.strip()}" if remarks and remarks.strip() else ""
    )
    _send_to_trip_document(db, trip, trip.dispatched_by_user_id or current_user.id, note[:1000])
    db.add(
        TripBypassLog(
            trip_id=trip.id,
            action=f"{MANUAL_ENTRY_ACTION}-approved",
            performed_by_user_id=current_user.id,
            reason=(remarks or "").strip() or None,
        )
    )
    db.commit()
    return {"message": "Approved. The trip is now in Trip Document for office review."}


@router.post("/{trip_id}/reject")
def reject_manual_entry(
    trip_id: int,
    reason: str = Body(..., embed=True),
    db: Session = Depends(get_db),
    current_user: User = Depends(require_superadmin),
):
    """Superadmin turns down a coordinator_admin's entry. The trip is
    cancelled and its shipment numbers are freed for a corrected entry."""
    reason = (reason or "").strip()
    if not reason:
        raise HTTPException(status_code=400, detail="A reason is required.")
    trip = _get_waiting_entry(db, trip_id)
    ensure_trip_unlocked(db, trip, "this trip")
    trip.status = TripStatus.CANCELLED
    trip.current_step = "CANCELLED"
    if trip.ticket_no:
        marker = f" {CANCELLED_TICKET_MARKER}{trip.id})"
        trip.ticket_no = trip.ticket_no[: 500 - len(marker)] + marker
    db.add(
        TripBypassLog(
            trip_id=trip.id,
            action=f"{MANUAL_ENTRY_ACTION}-rejected",
            performed_by_user_id=current_user.id,
            reason=reason,
        )
    )
    db.commit()
    return {"message": "Rejected. The entry was cancelled."}


# =========================
# BELL: entries waiting for superadmin approval
# =========================
@router.get("/waiting")
def list_waiting_entries(
    db: Session = Depends(get_db),
    current_user: User = Depends(require_superadmin),
):
    """Coordinator_admin entries still waiting for a superadmin -- what
    the Manual Entries alert bell shows (oldest first)."""
    trips = (
        db.query(Trip)
        .options(joinedload(Trip.driver).joinedload(User.employee))
        .filter(Trip.status == TripStatus.PENDING_MANUAL_APPROVAL)
        .all()
    )
    if not trips:
        return []
    logs = {
        log.trip_id: log
        for log in db.query(TripBypassLog).filter(
            TripBypassLog.trip_id.in_([t.id for t in trips]),
            TripBypassLog.action == MANUAL_ENTRY_ACTION,
        )
    }
    users = {
        u.id: u
        for u in db.query(User)
        .options(joinedload(User.employee))
        .filter(User.id.in_({log.performed_by_user_id for log in logs.values()}))
        .all()
    }
    result = []
    for trip in trips:
        log = logs.get(trip.id)
        creator = users.get(log.performed_by_user_id) if log else None
        result.append(
            {
                "trip_id": trip.id,
                "trip_code": trip.trip_code,
                "ticket_no": trip.ticket_no,
                "driver_name": display_name(trip.driver) if trip.driver else None,
                "trip_date": _fmt(trip.start_time),
                "entered_by": display_name(creator) if creator else None,
                "entered_at": _fmt(log.created_at) if log else None,
                "_sort": log.created_at if log else trip.created_at,
            }
        )
    result.sort(key=lambda r: r["_sort"])
    for r in result:
        r.pop("_sort")
    return result


# =========================
# VIEW ONE ENTRY
# =========================
@router.get("/{trip_id}")
def get_manual_entry(
    trip_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(_require_entry_access),
):
    """Everything entered for one manual entry, for the View window."""
    entry_log = (
        db.query(TripBypassLog)
        .filter(
            TripBypassLog.trip_id == trip_id,
            TripBypassLog.action == MANUAL_ENTRY_ACTION,
        )
        .first()
    )
    if not entry_log:
        raise HTTPException(status_code=404, detail="Manual entry not found.")

    trip = (
        db.query(Trip)
        .options(
            joinedload(Trip.driver).joinedload(User.employee),
            joinedload(Trip.vehicle_unit),
            joinedload(Trip.origin_store),
            joinedload(Trip.trip_rate_profile),
            joinedload(Trip.trip_helpers).joinedload(TripHelper.helper),
        )
        .filter(Trip.id == trip_id)
        .first()
    )
    if not trip:
        raise HTTPException(status_code=404, detail="Trip not found.")

    decision = (
        db.query(TripBypassLog)
        .filter(
            TripBypassLog.trip_id == trip.id,
            TripBypassLog.action.in_(
                [f"{MANUAL_ENTRY_ACTION}-approved", f"{MANUAL_ENTRY_ACTION}-rejected"]
            ),
        )
        .order_by(TripBypassLog.created_at.desc())
        .first()
    )
    user_ids = {entry_log.performed_by_user_id}
    if decision:
        user_ids.add(decision.performed_by_user_id)
    users = {
        u.id: u
        for u in db.query(User)
        .options(joinedload(User.employee))
        .filter(User.id.in_(user_ids))
        .all()
    }

    stops = (
        db.query(TripStop)
        .filter(TripStop.trip_id == trip.id)
        .order_by(TripStop.check_in_time.asc(), TripStop.id.asc())
        .all()
    )
    store_names = {
        s.id: s.name
        for s in db.query(Store)
        .filter(Store.id.in_([st.store_id for st in stops if st.store_id] or [0]))
        .all()
    }

    trip_files = (
        db.query(FileModel)
        .filter(FileModel.entity_type == "trip", FileModel.entity_id == trip.id)
        .order_by(FileModel.id.asc())
        .all()
    )
    stop_files = (
        db.query(FileModel)
        .filter(
            FileModel.entity_type == "trip_stop",
            FileModel.entity_id.in_([st.id for st in stops] or [0]),
            FileModel.document_type == "DELIVERY_PROOF_PHOTO",
        )
        .all()
    )
    pod_by_stop = {f.entity_id: f.file_url for f in stop_files}
    photo_labels = {
        "INVOICE_PHOTO": "Invoice",
        "LM_MANIFEST_PHOTO": "LM",
        "LM_CHECKOUT_STAMPED_PHOTO": "LM (stamped 'checkout')",
        "STAMPED_INVOICE_PHOTO": "LM (stamped 'check-in')",
    }

    def name_of(user_id):
        user = users.get(user_id)
        return display_name(user) if user else None

    vehicle = trip.vehicle_unit
    return {
        "trip_id": trip.id,
        "trip_code": trip.trip_code,
        "status": trip.status.value if hasattr(trip.status, "value") else trip.status,
        "awaiting_approval": trip.status == TripStatus.PENDING_MANUAL_APPROVAL,
        "driver_name": display_name(trip.driver) if trip.driver else None,
        "vehicle": (
            " - ".join(dict.fromkeys(filter(None, [vehicle.unit_code, vehicle.plate_number])))
            if vehicle
            else None
        ),
        "origin": trip.origin_store.name if trip.origin_store else None,
        "trip_category": (
            category_label(trip)
        ),
        "shipment_numbers": json.loads(trip.shipment_numbers)
        if trip.shipment_numbers
        else ([trip.ticket_no] if trip.ticket_no else []),
        "odometer_reading": trip.odometer_reading,
        "helpers": [
            f"{th.helper.first_name} {th.helper.last_name}"
            for th in trip.trip_helpers
            if th.helper
        ],
        "start_time": _fmt(trip.start_time),
        "end_time": _fmt(trip.end_time),
        "stops": [
            {
                "store_name": store_names.get(st.store_id, "Unknown store"),
                "shipment_numbers": shipments_for_store(trip, st.store_id),
                "arrived_at": _fmt(st.check_in_time),
                "delivered_at": _fmt(st.check_out_time),
                "pod_url": pod_by_stop.get(st.id),
            }
            for st in stops
        ],
        "photos": [
            {"label": photo_labels.get(f.document_type, f.document_type), "url": f.file_url}
            for f in trip_files
            if f.document_type in photo_labels
        ],
        "reason": entry_log.reason,
        "entered_by": name_of(entry_log.performed_by_user_id),
        "entered_at": _fmt(entry_log.created_at),
        "decision": (
            {
                "approved": decision.action.endswith("-approved"),
                "by": name_of(decision.performed_by_user_id),
                "at": _fmt(decision.created_at),
                "reason": decision.reason,
            }
            if decision
            else None
        ),
    }
