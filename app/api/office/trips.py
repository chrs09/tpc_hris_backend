# app/api/office/trips.py

from app.services.vehicle_assignment import trip_unit_flags
from datetime import datetime

from fastapi import APIRouter, Body, Depends, HTTPException
from sqlalchemy import func
from sqlalchemy.orm import Session, joinedload

from app.services.payroll_lock import ensure_trip_unlocked
from app.services.filing_deadline import ensure_trip_open
from app.core.database import get_db
from app.core.dependencies import get_current_user, require_role_or_module
from app.services.approval_chain import trips_for_me

from app.models.employees import Employee
from app.models.files import File
from app.models.gps_log import GPSLog
from app.models.trip_finance_review import (
    FinanceReviewStatus,
    TripFinanceReview,
)
from app.models.trip_helper import TripHelper
from app.models.trip_stops import TripStop
from app.models.trips import Trip, TripStatus
from app.models.user import User

from app.utils.timezone import utc_to_ph
from app.services.trip_remarks import (
    serialize_bypass_remarks,
    serialize_trip_remarks,
)
from app.utils.user_display import display_name as _display_name
from app.api.driver.trips import _load_planned_store_ids, shipments_for_store
from app.models.stores import Store
from app.services.trip_rates import category_label
from app.services.hub_scope import allowed_trip_groups, can_pick_helper, guard_trip_scope, in_groups, scope_trips
from app.services.user_roles import driver_employee_ids
from app.services.trip_source import trip_helpers


router = APIRouter(
    prefix="/office/trips",
    tags=["Office Trip Review"],
    dependencies=[Depends(guard_trip_scope)],
)


# =========================================================
# HELPER: UTC -> PHILIPPINE TIME
# =========================================================
def to_ph(dt):
    if not dt:
        return None

    return utc_to_ph(dt).strftime(
        "%b %d, %Y, %I:%M %p"
    )


# =========================================================
# GET PENDING OFFICE REVIEW TRIPS
#
# NOTE:
# Your current coordinator/admin approval endpoint sets:
#
# Trip.status = PENDING_FINANCE_REVIEW
# TripFinanceReview.status = FOR_REVIEW
#
# Therefore, this endpoint uses the TripFinanceReview record
# to determine which trips are waiting for review.
# =========================================================
# =========================================================
# GET PENDING OFFICE REVIEW TRIPS
# =========================================================
# =========================================================
# GET PENDING OFFICE REVIEW TRIPS
# =========================================================
@router.get("/pending")
def get_pending_office_review_trips(
    db: Session = Depends(get_db),
    current_user=Depends(get_current_user),
):
    reviews = (
        db.query(TripFinanceReview)
        .options(
            joinedload(TripFinanceReview.trip)
            .joinedload(Trip.driver),
            joinedload(TripFinanceReview.coordinator)
            .joinedload(User.employee),
        )
        .join(
            Trip,
            Trip.id == TripFinanceReview.trip_id,
        )
        .filter(
            Trip.status == TripStatus.PENDING_OFFICE_REVIEW,
            TripFinanceReview.status == FinanceReviewStatus.OFFICE_REVIEW,
            Trip.is_archived.is_(False),
        )
        .order_by(
            TripFinanceReview.coordinator_settlement_date.desc()
        )
    )
    reviews = scope_trips(reviews, allowed_trip_groups(db, current_user)).all()

    result = []
    for_me_ids = trips_for_me(
        db, [review.trip for review in reviews if review.trip], current_user, "trip_office"
    )
    helpers_by_trip = trip_helpers(db, [review.trip_id for review in reviews])
    from app.api.admin.trips import _trip_of_day

    trip_of_day = _trip_of_day(db, [review.trip for review in reviews if review.trip])

    for review in reviews:
        trip = review.trip

        if not trip:
            continue

        stops_count = (
            db.query(TripStop)
            .filter(
                TripStop.trip_id == trip.id
            )
            .count()
        )

        result.append(
            {
                "id": trip.id,
                "trip_id": trip.id,
                "for_me": trip.id in for_me_ids,
                "ticket_no": trip.ticket_no,
                # Trip Document cards: category and the crew.
                "trip_category": category_label(trip),
                "trip_category_code": (
                    (trip.trip_rate_profile.code or None) if trip.trip_rate_profile else None
                ),
                "helpers": helpers_by_trip.get(trip.id, []),
                # 2 = the driver's 2nd trip that day ("2nd trip of the day").
                "trip_of_day": trip_of_day.get(trip.id),
                **trip_unit_flags(trip),

                "status": (
                    trip.status.value
                    if hasattr(trip.status, "value")
                    else trip.status
                ),

                "review_status": (
                    review.status.value
                    if hasattr(review.status, "value")
                    else review.status
                ),

                "username": (
                    trip.driver.username
                    if trip.driver
                    else "-"
                ),

                "start_time": (
                    utc_to_ph(trip.start_time).strftime(
                        "%Y-%m-%d %I:%M:%S %p"
                    )
                    if trip.start_time
                    else None
                ),

                "end_time": (
                    utc_to_ph(trip.end_time).strftime(
                        "%Y-%m-%d %I:%M:%S %p"
                    )
                    if trip.end_time
                    else None
                ),

                "stops_count": stops_count,

                "coordinator_id": review.coordinator_id,
                "coordinator_name": _display_name(review.coordinator),
                "coordinator_remarks": review.coordinator_remarks,

                "coordinator_settlement_date": (
                    utc_to_ph(
                        review.coordinator_settlement_date
                    ).strftime("%b %d, %Y %I:%M %p")
                    if review.coordinator_settlement_date
                    else None
                ),

                "submitted_at": (
                    utc_to_ph(review.submitted_at).strftime(
                        "%b %d, %Y %I:%M %p"
                    )
                    if review.submitted_at
                    else None
                ),
            }
        )

    return result

# =========================================================
# REVIEW A SINGLE TRIP
#
# Returns:
# - Trip
# - Driver
# - Helpers
# - Vehicle
# - Rate profile
# - Origin
# - Start/end times
# - Coordinator remarks
# - Start photo
# - Stamped invoice photo
# - Stops
# - POD per stop
# - GPS logs
# =========================================================
@router.get("/{trip_id}/review")
def review_office_trip(
    trip_id: int,
    db: Session = Depends(get_db),
    current_user=Depends(get_current_user),
):
    # =====================================================
    # 1. GET TRIP + RELATED DATA
    # =====================================================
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

    if trip.status != TripStatus.PENDING_OFFICE_REVIEW:
        raise HTTPException(
            status_code=400,
            detail="Trip is not pending office review.",
        )

    # =====================================================
    # 2. GET + VALIDATE FINANCE/OFFICE REVIEW RECORD
    # Must happen before using finance_review.status.
    # =====================================================
    finance_review = (
        db.query(TripFinanceReview)
        .options(
            joinedload(TripFinanceReview.coordinator).joinedload(User.employee)
        )
        .filter(TripFinanceReview.trip_id == trip_id)
        .order_by(TripFinanceReview.id.desc())
        .first()
    )

    if not finance_review:
        raise HTTPException(
            status_code=404,
            detail="Trip review record not found.",
        )

    if finance_review.status != FinanceReviewStatus.OFFICE_REVIEW:
        raise HTTPException(
            status_code=400,
            detail="Trip is not awaiting office review.",
        )

    # =====================================================
    # 3. GET TRIP HELPERS
    # =====================================================
    trip_helpers = (
        db.query(Employee)
        .join(
            TripHelper,
            TripHelper.helper_id == Employee.id,
        )
        .filter(TripHelper.trip_id == trip_id)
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

    # =====================================================
    # 4. GET CHECKOUT PHOTOS (Invoice + LM -- each may have multiple
    # pages, plus the single LM stamped/marked "checkout")
    # =====================================================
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
        f.file_url for f in checkout_photos if f.document_type == "INVOICE_PHOTO"
    ]
    lm_photos = [
        f.file_url for f in checkout_photos if f.document_type == "LM_MANIFEST_PHOTO"
    ]
    lm_checkout_stamped_photo = next(
        (
            f.file_url
            for f in reversed(checkout_photos)
            if f.document_type == "LM_CHECKOUT_STAMPED_PHOTO"
        ),
        None,
    )

    # =====================================================
    # 5. GET STAMPED INVOICE / END TRIP PHOTO
    # =====================================================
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

    # =====================================================
    # 6. GET GPS LOGS
    # =====================================================
    gps_logs = (
        db.query(GPSLog)
        .filter(GPSLog.trip_id == trip_id)
        .order_by(GPSLog.created_at.asc())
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

    # =====================================================
    # 7. SORT STOPS
    # =====================================================
    sorted_stops = sorted(
        trip.stops,
        key=lambda stop: stop.check_in_time or datetime.min,
    )

    # =====================================================
    # 8. GET STOP IDS
    # =====================================================
    stop_ids = [stop.id for stop in sorted_stops]

    # =====================================================
    # 9. GET DELIVERY PROOF PHOTOS
    # =====================================================
    delivery_proof_photos = []

    if stop_ids:
        delivery_proof_photos = (
            db.query(File)
            .filter(
                File.entity_type == "trip_stop",
                File.entity_id.in_(stop_ids),
                File.document_type == "DELIVERY_PROOF_PHOTO",
            )
            .order_by(File.id.desc())
            .all()
        )

    # =====================================================
    # 9.5 GET UNLOADING PHOTOS
    # =====================================================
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

    # =====================================================
    # 10. CREATE POD + UNLOADING LOOKUPS
    # Only the newest photo for each stop is returned.
    # =====================================================
    delivery_proof_by_stop_id = {}

    for photo in delivery_proof_photos:
        if photo.entity_id not in delivery_proof_by_stop_id:
            delivery_proof_by_stop_id[photo.entity_id] = photo.file_url

    unloading_photo_by_stop_id = {}

    for photo in unloading_photos:
        if photo.entity_id not in unloading_photo_by_stop_id:
            unloading_photo_by_stop_id[photo.entity_id] = photo.file_url

    # =====================================================
    # 11. BUILD STOPS DATA
    # =====================================================
    stops_data = []

    for stop in sorted_stops:
        stops_data.append(
            {
                "id": stop.id,
                "store_name": (
                    stop.store.name
                    if stop.store
                    else "Unknown"
                ),
                "shipment_numbers": shipments_for_store(trip, stop.store_id),
                "check_in_time": to_ph(stop.check_in_time),
                "check_out_time": to_ph(stop.check_out_time),
                "lat_in": stop.lat_in,
                "long_in": stop.long_in,
                "lat_out": stop.lat_out,
                "long_out": stop.long_out,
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
                "allowed_radius": (
                    stop.store.allowed_radius_meters
                    if stop.store
                    else None
                ),
                "unloading_photo": unloading_photo_by_stop_id.get(stop.id),
                "delivery_proof_photo": (
                    delivery_proof_by_stop_id.get(stop.id)
                ),
            }
        )

    # =====================================================
    # 12. RETURN COMPLETE REVIEW DATA
    # =====================================================
    return {
        # Remarks the coordinator added after approving (photos are
        # locked by then) -- see add_trip_remark in app/api/admin/trips.py.
        "added_remarks": serialize_trip_remarks(db, trip.id),
        # Steps done on the driver's behalf (Trip Bypass / Manual
        # Entries), with the reason given for each.
        "bypass_remarks": serialize_bypass_remarks(db, trip.id),
        "review_id": finance_review.id,
        "review_status": (
            finance_review.status.value
            if hasattr(finance_review.status, "value")
            else finance_review.status
        ),
        "coordinator_id": finance_review.coordinator_id,
        "coordinator_name": _display_name(finance_review.coordinator),
        "coordinator_remarks": finance_review.coordinator_remarks,
        "coordinator_settlement_date": to_ph(
            finance_review.coordinator_settlement_date
        ),
        "submitted_at": to_ph(finance_review.submitted_at),
        "office_reviewer_id": finance_review.office_reviewer_id,
        "office_remarks": finance_review.office_remarks,
        "office_reviewed_at": to_ph(
            finance_review.office_reviewed_at
        ),

        "trip_id": trip.id,
        "ticket_no": trip.ticket_no,
        **trip_unit_flags(trip),
        "status": (
            trip.status.value
            if hasattr(trip.status, "value")
            else trip.status
        ),

        "vehicle": (
            {
                "id": trip.vehicle_unit.id,
                "unit_code": trip.vehicle_unit.unit_code,
                "plate_number": trip.vehicle_unit.plate_number,
            }
            if trip.vehicle_unit
            else None
        ),

        "trip_rate_profile": (
            {
                "id": trip.trip_rate_profile.id,
                "profile_name": trip.trip_rate_profile.profile_name,
                "helper_count": trip.trip_rate_profile.helper_count,
            }
            if trip.trip_rate_profile
            else None
        ),

        "driver_first_name": (
            trip.driver.employee.first_name
            if trip.driver and trip.driver.employee
            else "-"
        ),
        "driver_last_name": (
            trip.driver.employee.last_name
            if trip.driver and trip.driver.employee
            else "-"
        ),

        "helpers": helpers_data,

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

        "start_time": to_ph(trip.start_time),
        "end_time": to_ph(trip.end_time),

        "invoice_photos": invoice_photos,
        "lm_photos": lm_photos,
        "lm_checkout_stamped_photo": lm_checkout_stamped_photo,
        "stamped_invoice_photo": (
            stamped_invoice_photo.file_url
            if stamped_invoice_photo
            else None
        ),

        "stops": stops_data,
        "gps_logs": gps_logs_data,
    }

# =========================================================
# FORWARD / APPROVE OFFICE REVIEW
#
# IMPORTANT:
# This endpoint assumes your TripFinanceReview model has:
#
# office_reviewer_id
# office_remarks
# office_reviewed_at
#
# If those columns do not exist yet, they must be added
# before using this endpoint.
# =========================================================
@router.post("/{trip_id}/forward-to-finance")
def forward_trip_to_finance(
    trip_id: int,
    remarks: str = Body(..., embed=True),
    db: Session = Depends(get_db),
    current_user=Depends(get_current_user),
):
    # =====================================================
    # VALIDATE REMARKS
    # =====================================================
    if not remarks or not remarks.strip():
        raise HTTPException(
            status_code=400,
            detail="Office remarks are required.",
        )

    # =====================================================
    # GET TRIP
    # =====================================================
    trip = (
        db.query(Trip)
        .filter(
            Trip.id == trip_id
        )
        .first()
    )

    if not trip:
        raise HTTPException(
            status_code=404,
            detail="Trip not found.",
        )
    ensure_trip_unlocked(db, trip, "this trip")
    ensure_trip_open(db, trip, current_user, "approve")

    if trip.status != TripStatus.PENDING_OFFICE_REVIEW:
        raise HTTPException(
            status_code=400,
            detail="Trip is not pending office review.",
        )

    # =====================================================
    # GET REVIEW RECORD
    # =====================================================
    finance_review = (
        db.query(TripFinanceReview)
        .filter(
            TripFinanceReview.trip_id == trip_id
        )
        .first()
    )

    if not finance_review:
        raise HTTPException(
            status_code=404,
            detail="Finance review record not found.",
        )

    if finance_review.status != FinanceReviewStatus.OFFICE_REVIEW:
        raise HTTPException(
            status_code=400,
            detail="Trip has already been processed.",
        )

    # =====================================================
    # SAVE OFFICE REVIEW
    # =====================================================
    finance_review.office_reviewer_id = current_user.id

    finance_review.office_remarks = remarks.strip()

    finance_review.office_reviewed_at = datetime.utcnow()

    finance_review.status = FinanceReviewStatus.FINANCE_REVIEW

    # =====================================================
    # MOVE TRIP TO FINANCE
    # =====================================================
    trip.status = TripStatus.PENDING_FINANCE_REVIEW

    db.commit()

    db.refresh(finance_review)

    return {
        "message": "Trip forwarded to Finance successfully.",
        "trip_id": trip.id,
        "review_id": finance_review.id,
        "review_status": finance_review.status.value,
        "trip_status": trip.status.value,
        "office_reviewed_at": to_ph(
            finance_review.office_reviewed_at
        ),
    }


# =========================================================
# RETURN TO TRIP APPROVAL (correction requested)
#
# Office found a problem while reviewing the trip (missing/wrong
# photos, a discrepancy, etc.) and sends it back to the coordinator's
# Trip Approval queue with a reason, instead of forwarding it to
# Finance. Reuses the same TripFinanceReview row rather than deleting
# it -- trip_id is unique on that table, and approve_trip (see
# app/api/admin/trips.py) knows to reuse a RETURNED review instead of
# rejecting the re-approval as a duplicate.
# =========================================================
@router.post("/{trip_id}/return-to-approval")
def return_trip_to_approval(
    trip_id: int,
    remarks: str = Body(..., embed=True),
    db: Session = Depends(get_db),
    current_user=Depends(
        require_role_or_module(
            roles=["admin", "superadmin", "coordinator_admin", "office_admin"],
            module_key="trip_management.office_trip_review",
        )
    ),
):
    if not remarks or not remarks.strip():
        raise HTTPException(
            status_code=400,
            detail="A reason is required to send this trip back for correction.",
        )

    trip = db.query(Trip).filter(Trip.id == trip_id).first()

    if not trip:
        raise HTTPException(status_code=404, detail="Trip not found.")
    ensure_trip_unlocked(db, trip, "this trip")

    if trip.status != TripStatus.PENDING_OFFICE_REVIEW:
        raise HTTPException(
            status_code=400,
            detail="Trip is not pending office review.",
        )

    finance_review = (
        db.query(TripFinanceReview)
        .filter(TripFinanceReview.trip_id == trip_id)
        .first()
    )

    if not finance_review:
        raise HTTPException(
            status_code=404,
            detail="Finance review record not found.",
        )

    if finance_review.status != FinanceReviewStatus.OFFICE_REVIEW:
        raise HTTPException(
            status_code=400,
            detail="Trip has already been processed.",
        )

    trip.status = TripStatus.PENDING_APPROVAL

    finance_review.status = FinanceReviewStatus.RETURNED
    # A new return starts fresh: no coordinator assigned to fix it yet.
    finance_review.resolver_user_id = None
    finance_review.resolver_note = None
    finance_review.resolver_assigned_by_user_id = None
    finance_review.resolver_assigned_at = None
    finance_review.resolved_at = None
    finance_review.resolved_note = None
    finance_review.return_reason = remarks.strip()
    finance_review.returned_by_user_id = current_user.id
    finance_review.returned_at = datetime.utcnow()

    db.commit()
    db.refresh(finance_review)

    return {
        "message": "Trip sent back to Trip Approval.",
        "trip_id": trip.id,
        "trip_status": trip.status.value,
        "review_status": finance_review.status.value,
        "return_reason": finance_review.return_reason,
        "returned_at": to_ph(finance_review.returned_at),
    }


# =========================================================
# ARCHIVE (soft delete)
#
# Lets office staff clean up test/junk trips out of the pending review
# queue without deleting the row (same is_archived/archived_at/
# archived_by_user_id columns the Admin Trips archive endpoint uses --
# see app/api/admin/trips.py's archive_trip). Unlike that endpoint,
# this one is not restricted to PENDING_APPROVAL/COMPLETED trips --
# trips land here in PENDING_OFFICE_REVIEW, and a test trip run all the
# way through the driver flow needs to be archivable regardless of its
# current status.
# =========================================================
@router.post("/{trip_id}/archive")
def archive_office_review_trip(
    trip_id: int,
    db: Session = Depends(get_db),
    current_user=Depends(
        require_role_or_module(
            roles=["admin", "superadmin", "coordinator_admin", "office_admin"],
            module_key="trip_management.office_trip_review",
        )
    ),
):
    trip = db.query(Trip).filter(Trip.id == trip_id).first()

    if not trip:
        raise HTTPException(status_code=404, detail="Trip not found.")
    ensure_trip_unlocked(db, trip, "this trip")

    if trip.is_archived:
        raise HTTPException(status_code=400, detail="Trip is already archived.")

    trip.is_archived = True
    trip.archived_at = datetime.utcnow()
    trip.archived_by_user_id = current_user.id

    db.commit()

    return {"message": "Trip archived.", "trip_id": trip.id}


# =========================================================
# TRIP DOCUMENTS: every trip with its document status
# (Trip Management -> Trip Document -> All Trips)
# =========================================================
# The status is worked out from where the trip is in the flow -- nothing
# extra is stored. Order and wording agreed for the Trip Documents ticket.
PENDING_AFTER_HOURS = 48

DOCUMENT_STATUSES = [
    {"key": "assigned", "no": 1, "label": "Assigned", "responsible": "Coordinator",
     "meaning": "Trip assigned to driver"},
    {"key": "delivered", "no": 2, "label": "Delivered", "responsible": "Driver",
     "meaning": "Delivery completed; driver returned to base"},
    {"key": "submitted", "no": 3, "label": "Submitted", "responsible": "Coordinator",
     "meaning": "Initial documents reviewed and forwarded to Office"},
    {"key": "pending", "no": 4, "label": "Pending", "responsible": "Office",
     "meaning": f"Not acknowledged within {PENDING_AFTER_HOURS} hours"},
    {"key": "returned", "no": 5, "label": "Returned", "responsible": "Office / assigned resolver",
     "meaning": "Document issue needs resolution"},
    {"key": "verified", "no": 6, "label": "Verified", "responsible": "Office",
     "meaning": "Documents checked, complete, and correct; forwarded to Finance"},
    {"key": "cleared", "no": 7, "label": "Cleared", "responsible": "Finance",
     "meaning": "Finance review completed; eligible for payroll processing"},
    {"key": "blocked", "no": 8, "label": "Blocked", "responsible": "Finance",
     "meaning": "Not valid"},
]
_STATUS_BY_KEY = {row["key"]: row for row in DOCUMENT_STATUSES}

_require_documents = require_role_or_module(
    roles=["superadmin", "coordinator_admin", "office_admin"],
    module_key="trip_management.office_trip_review",
)


def document_status(trip: Trip, review: TripFinanceReview | None, now: datetime):
    """-> (status key, since datetime). None key = cancelled."""
    status = trip.status
    review_status = review.status if review else None
    if status == TripStatus.CANCELLED:
        return None, trip.end_time or trip.created_at
    if status in (TripStatus.ASSIGNED, TripStatus.ACTIVE):
        return "assigned", trip.created_at
    if review_status == FinanceReviewStatus.RETURNED and status == TripStatus.PENDING_APPROVAL:
        return "returned", review.returned_at
    if status in (TripStatus.PENDING_APPROVAL, TripStatus.PENDING_MANUAL_APPROVAL):
        return "delivered", trip.end_time
    if status == TripStatus.PENDING_OFFICE_REVIEW:
        sent = (review.coordinator_settlement_date or review.submitted_at) if review else None
        late = sent and (now - sent).total_seconds() >= PENDING_AFTER_HOURS * 3600
        return ("pending" if late else "submitted"), sent
    if review_status == FinanceReviewStatus.BLOCKED:
        return "blocked", review.blocked_at
    if status == TripStatus.PENDING_FINANCE_REVIEW:
        return "verified", review.office_reviewed_at if review else None
    if status == TripStatus.COMPLETED:
        return "cleared", review.approved_at if review else trip.end_time
    return "delivered", trip.end_time


def _ordinal(n: int) -> str:
    if 10 <= n % 100 <= 20:
        return f"{n}th"
    return f"{n}{ {1: 'st', 2: 'nd', 3: 'rd'}.get(n % 10, 'th') }"


def _trip_orders(db: Session, trips: list) -> dict:
    """{trip_id: {employee_id: n}} -- for each person on the trip (driver
    and helpers, by employee id) which trip of their day it is (PH date,
    by start time): 1 = their 1st trip that day, 2 = 2nd... Same idea as
    payroll's 1st / Next. Cancelled and archived trips don't count."""
    from datetime import time as _time, timedelta

    from app.utils.timezone import ph_to_utc, utc_to_ph_date

    if not trips:
        return {}
    days = {utc_to_ph_date(t.start_time or t.created_at) for t in trips}
    days.discard(None)
    if not days:
        return {}
    lo = ph_to_utc(datetime.combine(min(days), _time.min))
    hi = ph_to_utc(datetime.combine(max(days) + timedelta(days=1), _time.min))
    when = func.coalesce(Trip.start_time, Trip.created_at)
    day_trips = (
        db.query(Trip)
        .options(joinedload(Trip.driver).joinedload(User.employee), joinedload(Trip.trip_helpers))
        .filter(
            Trip.is_archived.is_(False),
            Trip.status != TripStatus.CANCELLED,
            when >= lo,
            when < hi,
        )
        .order_by(when.asc(), Trip.id.asc())
        .all()
    )
    seen: dict = {}  # (employee_id, date) -> count so far
    out: dict = {}
    for t in day_trips:
        day = utc_to_ph_date(t.start_time or t.created_at)
        people = set()
        if t.driver and t.driver.employee:
            people.add(t.driver.employee.id)
        people.update(h.helper_id for h in t.trip_helpers)
        mine = {}
        for emp_id in people:
            seen[(emp_id, day)] = seen.get((emp_id, day), 0) + 1
            mine[emp_id] = seen[(emp_id, day)]
        out[t.id] = mine
    return out


def trip_outlet_names(db: Session, trips: list) -> dict:
    """{trip_id: [outlet name, ...]} -- the destination stores picked at
    dispatch (planned stops, in order), else the single destination."""
    planned = {}
    for t in trips:
        ids = _load_planned_store_ids(t) or ([t.destination_store_id] if t.destination_store_id else [])
        planned[t.id] = ids
    all_ids = {i for ids in planned.values() for i in ids}
    names = (
        {s.id: s.name for s in db.query(Store.id, Store.name).filter(Store.id.in_(all_ids))}
        if all_ids
        else {}
    )
    return {tid: [names[i] for i in ids if i in names] for tid, ids in planned.items()}


@router.get("/documents")
def get_trip_documents(
    status: str | None = None,
    driver_id: int | None = None,
    # Shipment number, ticket or trip code (part of it).
    q: str | None = None,
    # Period covered: trip date (PH), "YYYY-MM-DD", both inclusive.
    date_from: str | None = None,
    date_to: str | None = None,
    # "posted": the period is on the posted date (Finance's final approval)
    # instead of the trip date -- only posted (cleared) trips then.
    date_basis: str | None = None,
    include_cancelled: bool = False,
    db: Session = Depends(get_db),
    current_user=Depends(_require_documents),
):
    """Every trip in the period with its document status, who's
    responsible for it now, and how many trips are in each status."""
    from datetime import date as _date, time as _time, timedelta

    from sqlalchemy import func, or_

    from app.utils.timezone import ph_to_utc

    def parse(value, label):
        try:
            return _date.fromisoformat(value) if value else None
        except ValueError:
            raise HTTPException(status_code=400, detail=f"Invalid {label} date.")

    start = parse(date_from, "from")
    end = parse(date_to, "to")
    by_posted = (date_basis or "").strip().lower() == "posted"
    when = (
        TripFinanceReview.approved_at
        if by_posted
        else func.coalesce(Trip.start_time, Trip.created_at)
    )

    allowed = allowed_trip_groups(db, current_user)  # CDC / CPDC only
    query = (
        scope_trips(db.query(Trip), allowed)
        .options(
            joinedload(Trip.driver).joinedload(User.employee),
            joinedload(Trip.vehicle_unit),
            joinedload(Trip.finance_review).joinedload(TripFinanceReview.finance_reviewer),
            joinedload(Trip.trip_rate_profile),
            joinedload(Trip.trip_helpers).joinedload(TripHelper.helper),
        )
        .filter(Trip.is_archived.is_(False))
    )
    if by_posted:
        query = query.join(TripFinanceReview, TripFinanceReview.trip_id == Trip.id).filter(
            Trip.status == TripStatus.COMPLETED,
            TripFinanceReview.approved_at.isnot(None),
        )
    if start:
        query = query.filter(when >= ph_to_utc(datetime.combine(start, _time.min)))
    if end:
        query = query.filter(when < ph_to_utc(datetime.combine(end + timedelta(days=1), _time.min)))
    if driver_id:
        query = query.filter(Trip.driver_id == driver_id)
    term = (q or "").strip()
    if term:
        like = f"%{term}%"
        query = query.filter(
            or_(
                Trip.ticket_no.ilike(like),
                Trip.shipment_numbers.ilike(like),
                Trip.trip_code.ilike(like),
            )
        )

    now = datetime.utcnow()
    counts = {row["key"]: 0 for row in DOCUMENT_STATUSES}
    rows = []
    trips = query.order_by(when.desc()).all()
    helpers_by_trip = trip_helpers(db, [t.id for t in trips])
    from app.api.admin.trips import _trip_of_day

    trip_of_day = _trip_of_day(db, trips)
    orders = _trip_orders(db, trips)
    outlet_names = trip_outlet_names(db, trips)
    for trip in trips:
        review = trip.finance_review
        key, since = document_status(trip, review, now)
        if key is None and not include_cancelled:
            continue
        if key:
            counts[key] += 1
        if status and key != status:
            continue
        meta = _STATUS_BY_KEY.get(key, {"key": "cancelled", "no": 9, "label": "Cancelled",
                                         "responsible": "-", "meaning": "Trip cancelled"})
        note = None
        if key == "returned" and review:
            note = review.return_reason
            if review.resolver_user_id and not review.resolved_at:
                note = f"{note} · With coordinator to fix"
            elif review.resolver_user_id and review.resolved_at:
                note = f"{note} · Fixed, back with coordinator admin"
        elif key == "blocked" and review:
            note = review.block_reason
        driver_emp = trip.driver.employee if trip.driver else None
        # Posted: when the last approver (Finance) approved it -- cleared
        # trips only.
        posted = review.approved_at if review and key == "cleared" else None
        order = orders.get(trip.id, {})
        driver_no = order.get(driver_emp.id) if driver_emp else None
        rows.append({
            "trip_id": trip.id,
            "trip_code": trip.trip_code,
            "ticket_no": trip.ticket_no,
            "driver_id": trip.driver_id,
            "driver_employee_id": driver_emp.id if driver_emp else None,
            "driver_name": _display_name(trip.driver) if trip.driver else None,
            # Which trip of the driver's day it is (1 = 1st), and each
            # helper's own count -- a helper may have ridden other trips.
            "trip_no": driver_no,
            "trip_no_label": _ordinal(driver_no) if driver_no else None,
            # Each helper: employee id (Driver / helper filter key), their
            # own trip of the day, and the name (tagged when a driver rode
            # as helper). One list -- a second "helpers" key used to
            # overwrite this one without employee ids.
            "helpers": [
                {
                    **h,
                    "employee_id": h["id"],
                    "trip_no": order.get(h["id"]),
                }
                for h in helpers_by_trip.get(trip.id, [])
            ],
            "plate_number": trip.vehicle_unit.plate_number if trip.vehicle_unit else None,
            # Outlets the shipment(s) go to, in the dispatch order.
            "outlets": outlet_names.get(trip.id, []),
            "trip_category": category_label(trip),
            "trip_category_code": (trip.trip_rate_profile.code or None) if trip.trip_rate_profile else None,
            "trip_of_day": trip_of_day.get(trip.id),
            "trip_date": to_ph(trip.start_time or trip.created_at),
            "status": meta["key"],
            "status_no": meta["no"],
            "status_label": meta["label"],
            # Where it waits in the approval flow (All Trips "Now at").
            "trip_status": trip.status.value if hasattr(trip.status, "value") else trip.status,
            "trip_archived": bool(trip.is_archived),
            "trip_returned": bool(review and review.status == FinanceReviewStatus.RETURNED),
            "responsible": meta["responsible"],
            "meaning": meta["meaning"],
            "since": to_ph(since),
            "posted_at": to_ph(posted),
            # "YYYY-MM-DD" (PH), for sorting and the Excel export.
            "posted_date": utc_to_ph(posted).date().isoformat() if posted else None,
            "posted_by": (
                _display_name(review.finance_reviewer)
                if posted and review.finance_reviewer
                else None
            ),
            "hours_waiting": (
                int((now - since).total_seconds() // 3600)
                if since and key in ("submitted", "pending")
                else None
            ),
            "note": note,
        })

    return {
        "statuses": DOCUMENT_STATUSES,
        "counts": counts,
        "total": sum(counts.values()),
        "trips": rows,
        # Driver / helper filter: every active driver and helper, not only
        # those with trips in the chosen dates.
        "people": _all_drivers_and_helpers(db, allowed),
    }


def _all_drivers_and_helpers(db: Session, allowed: set[str] | None = None) -> list[dict]:
    """[{key, name, role}] -- key matches the page's: "e<employee id>", or
    "u<user id>" for a driver account with no employee record.

    Drivers: driver accounts, plus employees in a per-trip driver payroll
    group (e.g. CdcDriver) or whose position / department says driver.
    Helpers: employees in a per-trip helper payroll group (e.g. CdcHelper)
    or whose position / department says helper."""
    from sqlalchemy import or_

    from app.models.user import UserRole
    from app.services.payroll_groups import active_groups, departments_of

    driver_depts, helper_depts = set(), set()
    for group in active_groups(db):
        target = {"per_trip_driver": driver_depts, "per_trip_helper": helper_depts}.get(group.pay_basis)
        if target is not None:
            target.update(d.strip().lower() for d in departments_of(group))

    people: dict[str, dict] = {}

    def add(key, name, role):
        entry = people.setdefault(key, {"key": key, "name": name, "roles": set()})
        entry["roles"].add(role)

    for user in (
        db.query(User)
        .options(joinedload(User.employee))
        .filter(User.role == UserRole.DRIVER, User.is_active.is_(True))
    ):
        if not in_groups(user.employee, allowed):
            continue
        add(f"e{user.employee_id}" if user.employee_id else f"u{user.id}", _display_name(user), "Driver")

    for emp in db.query(Employee).filter(
        Employee.is_active == 1,
        or_(
            Employee.position.ilike("%helper%"),
            Employee.position.ilike("%driver%"),
            Employee.department.ilike("%helper%"),
            Employee.department.ilike("%driver%"),
            func.lower(Employee.department).in_(driver_depts | helper_depts or {""}),
        ),
    ):
        if not can_pick_helper(emp, allowed):
            continue
        dept = (emp.department or "").strip().lower()
        pos = (emp.position or "").lower()
        name = f"{emp.first_name} {emp.last_name}".strip()
        if dept in helper_depts or "helper" in pos or "helper" in dept:
            add(f"e{emp.id}", name, "Helper")
        if dept in driver_depts or "driver" in pos or "driver" in dept:
            add(f"e{emp.id}", name, "Driver")
    return sorted(
        (
            {"key": p["key"], "name": p["name"] or p["key"], "role": " & ".join(sorted(p["roles"]))}
            for p in people.values()
        ),
        key=lambda p: p["name"].lower(),
    )
