"""Trip Management -> Correction Requests / Correction History.

Coordinators / operations request a correction to a finished trip with a
reason; Finance approves (the trip changes, its old values are kept on the
correction) or rejects. Rules: app/services/trip_corrections.py.

Helper change on a trip on the road: the same request, helpers only, but
approved up the Org Chart from the driver's unit by heads with "Trip
Helper Change" ticked (approval_chain; superadmin may decide any time).
They see it under Approvals -> Trip Helper Change. No head set up = the
usual Finance approval."""

import json
from datetime import datetime

from fastapi import APIRouter, Body, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy import or_
from sqlalchemy.orm import Session, joinedload

from app.core.database import get_db
from app.core.dependencies import get_current_user, require_role_or_module
from app.models.employees import Employee
from app.models.trip_bypass_log import TripBypassLog
from app.models.trip_correction import TripCorrection
from app.models.trips import Trip, TripStatus
from app.models.user import User
from app.models.vehicle_unit import VehicleUnit
from app.services import correction_window as W
from app.services import trip_corrections as C
from app.services.filing_deadline import ensure_trip_open
from app.services.hub_scope import (
    allowed_trip_groups,
    can_pick_helper,
    ensure_driver,
    ensure_trip,
    guard_trip_scope,
    in_groups,
    scope_trips,
    visible_trip_ids,
)
from app.services.approval_chain import (
    acting_index,
    append_log,
    describe_chain,
    dump_chain,
    load_json_list,
    log_skipped,
    resolve_chain,
)
from app.services.user_roles import driver_user_condition
from app.utils.timezone import utc_to_ph
from app.utils.user_display import display_name

router = APIRouter(
    prefix="/trip-corrections",
    tags=["Trip Corrections"],
    dependencies=[Depends(guard_trip_scope)],
)

REQUESTER_ROLES = ["superadmin", "coordinator_admin", "coordinator"]
REQUESTER_KEY = "trip_management.trip_corrections"
APPROVER_ROLES = ["admin", "superadmin"]
APPROVER_KEY = "finance.finance_trips"

_require_requester = require_role_or_module(roles=REQUESTER_ROLES, module_key=REQUESTER_KEY)
_require_approver = require_role_or_module(roles=APPROVER_ROLES, module_key=APPROVER_KEY)
_require_viewer = require_role_or_module(
    roles=REQUESTER_ROLES + APPROVER_ROLES, module_key=[REQUESTER_KEY, APPROVER_KEY]
)
# Helper change on a trip on the road: also from the Trip Dashboard.
DASHBOARD_ROLES = ["admin", "superadmin", "coordinator_admin", "coordinator"]
DASHBOARD_KEY = "trip_management.trip_dashboard"
KIND = "trip_helper_change"


def _chain(c: TripCorrection) -> list[int]:
    return [int(i) for i in load_json_list(c.approval_chain)]


def _role(user) -> str:
    return (getattr(user.role, "value", user.role) or "").lower()


def _can(db: Session, user: User, roles: list[str], key: str) -> bool:
    """Same rule as require_role_or_module, without raising."""
    try:
        require_role_or_module(roles=roles, module_key=key)(None, user, db)
        return True
    except HTTPException:
        return False


def _fmt(dt):
    return utc_to_ph(dt).strftime("%b %d, %Y %I:%M %p") if dt else None


def _serialize(db: Session, c: TripCorrection) -> dict:
    requested = json.loads(c.requested or "{}")
    original = json.loads(c.original or "{}")
    trip = c.trip
    return {
        "id": c.id,
        "trip_id": c.trip_id,
        "trip_code": trip.trip_code if trip else None,
        "ticket_no": trip.ticket_no if trip else None,
        "trip_status": getattr(trip.status, "value", trip.status) if trip else None,
        "driver_name": display_name(trip.driver) if trip and trip.driver else None,
        "status": c.status,
        "reason": c.reason,
        "changes": [
            {
                "field": field,
                "label": C.FIELD_LABELS.get(field, field),
                "from": C.describe(db, field, original.get(field)),
                "to": C.describe(db, field, value),
            }
            for field, value in requested.items()
        ],
        "requested_by": display_name(c.requested_by) if c.requested_by else None,
        "requested_by_user_id": c.requested_by_user_id,
        "requested_at": _fmt(c.requested_at),
        "decided_by": display_name(c.decided_by) if c.decided_by else None,
        "decided_at": _fmt(c.decided_at),
        "decision_note": c.decision_note,
        # Helper change on a trip on the road (Org Chart chain).
        "helper_change": bool(c.approval_chain),
        **describe_chain(db, c.approval_chain, c.approval_step, c.approval_log, c.status != "pending"),
    }


def _mine(user: User, c: TripCorrection) -> bool:
    """Filed by them, or sent to them on the Org Chart: theirs to follow
    whatever their CDC / CPDC limit."""
    return c.requested_by_user_id == user.id or user.id in _chain(c)


def _can_decide(db: Session, user: User, c: TripCorrection) -> bool:
    """Chain: the head whose turn it is (or a superadmin). No chain:
    Finance (the approver tick / roles), for trips they may view."""
    if c.status != "pending":
        return False
    if not _mine(user, c) and not visible_trip_ids(db, [c.trip_id], allowed_trip_groups(db, user)):
        return False
    if c.approval_chain:
        if _role(user) == "superadmin":
            return True
        acting, _ = acting_index(db, _chain(c), c.approval_step, user.id)
        return acting is not None
    return _can(db, user, APPROVER_ROLES, APPROVER_KEY)


@router.get("")
def list_corrections(
    view: str = "requests",  # requests = pending; history = decided / cancelled
    q: str | None = None,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    # Org Chart heads without the Trip Corrections tick see only the helper
    # changes that went through them.
    sees_all = _can(db, current_user, REQUESTER_ROLES + APPROVER_ROLES, [REQUESTER_KEY, APPROVER_KEY])
    query = (
        db.query(TripCorrection)
        .options(
            joinedload(TripCorrection.trip).joinedload(Trip.driver).joinedload(User.employee),
            joinedload(TripCorrection.requested_by).joinedload(User.employee),
            joinedload(TripCorrection.decided_by).joinedload(User.employee),
        )
        .join(Trip, Trip.id == TripCorrection.trip_id)
    )
    if view == "history":
        query = query.filter(TripCorrection.status != "pending").order_by(
            TripCorrection.decided_at.desc(), TripCorrection.id.desc()
        )
    else:
        query = query.filter(TripCorrection.status == "pending").order_by(TripCorrection.requested_at.asc())
    term = (q or "").strip()
    if term:
        like = f"%{term}%"
        query = query.filter(or_(Trip.trip_code.ilike(like), Trip.ticket_no.ilike(like)))
    allowed = allowed_trip_groups(db, current_user)
    if not sees_all:
        query = query.filter(TripCorrection.approval_chain.like(f"%{current_user.id}%"))
    elif allowed is not None:
        # Their CDC / CPDC trips, plus corrections they filed or decide.
        query = query.filter(
            or_(
                Trip.id.in_(scope_trips(db.query(Trip.id), allowed)),
                TripCorrection.requested_by_user_id == current_user.id,
                TripCorrection.approval_chain.like(f"%{current_user.id}%"),
            )
        )
    rows = query.limit(300).all()
    if not sees_all:
        rows = [c for c in rows if current_user.id in _chain(c)]
    elif allowed is not None:
        seen = visible_trip_ids(db, [c.trip_id for c in rows], allowed)
        rows = [c for c in rows if c.trip_id in seen or _mine(current_user, c)]
    return {
        "corrections": [
            {**_serialize(db, c), "can_decide": _can_decide(db, current_user, c)} for c in rows
        ],
        "pending_count": scope_trips(
            db.query(TripCorrection).join(Trip, Trip.id == TripCorrection.trip_id), allowed
        )
        .filter(TripCorrection.status == "pending")
        .count(),
        "can_request": _can(db, current_user, REQUESTER_ROLES, REQUESTER_KEY),
        "can_approve": _can(db, current_user, APPROVER_ROLES, APPROVER_KEY),
    }


@router.get("/trip-search")
def search_correctable_trips(
    q: str,
    db: Session = Depends(get_db),
    current_user: User = Depends(_require_requester),
):
    """Finished, not-cleared trips matching a trip code or shipment number."""
    term = q.strip()
    if len(term) < 3:
        return []
    like = f"%{term}%"
    trips = (
        scope_trips(db.query(Trip), allowed_trip_groups(db, current_user))
        .options(joinedload(Trip.driver).joinedload(User.employee))
        .filter(
            # On the road: helpers only (Org Chart approval).
            Trip.status.in_((*C.CORRECTABLE, TripStatus.COMPLETED, TripStatus.ACTIVE)),
            Trip.is_archived.is_(False),
            or_(Trip.trip_code.ilike(like), Trip.ticket_no.ilike(like)),
        )
        .order_by(Trip.id.desc())
        .limit(15)
        .all()
    )
    return [
        {
            "id": t.id,
            "trip_code": t.trip_code,
            "ticket_no": t.ticket_no,
            "driver_name": display_name(t.driver) if t.driver else None,
            "trip_date": _fmt(t.start_time),
            "status": getattr(t.status, "value", t.status),
            # Finished trips: correctable until the earlier of payment
            # date and the day Finance closes the month.
            "window": None if C.is_helper_change(t) else W.window(db, t),
        }
        for t in trips
    ]


@router.get("/trip/{trip_id}")
def get_trip_for_correction(
    trip_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """The trip's current values and the choices for the correction form."""
    trip = db.get(Trip, trip_id)
    if not trip:
        raise HTTPException(status_code=404, detail="Trip not found.")
    _check_requester(db, current_user, trip)
    C.check_correctable(db, trip)
    pending = (
        db.query(TripCorrection.id)
        .filter(TripCorrection.trip_id == trip.id, TripCorrection.status == "pending")
        .first()
    )
    drivers = (
        db.query(User)
        .options(joinedload(User.employee))
        .filter(driver_user_condition())
        .order_by(User.username.asc())
        .all()
    )
    helpers = (
        db.query(Employee)
        .filter(Employee.position.ilike("helper"))
        .order_by(Employee.first_name.asc())
        .all()
    )
    vehicles = db.query(VehicleUnit).order_by(VehicleUnit.unit_code.asc()).all()
    # Only the CDC / CPDC people they work with, plus who's on the trip now.
    allowed = allowed_trip_groups(db, current_user)
    on_trip = {h.helper_id for h in trip.trip_helpers}
    drivers = [d for d in drivers if d.id == trip.driver_id or in_groups(d.employee, allowed)]
    helpers = [h for h in helpers if h.id in on_trip or can_pick_helper(h, allowed)]
    return {
        "trip": {
            "id": trip.id,
            "trip_code": trip.trip_code,
            "ticket_no": trip.ticket_no,
            "status": getattr(trip.status, "value", trip.status),
        },
        # On the road: only the helpers can be changed.
        "helpers_only": C.is_helper_change(trip),
        "window": None if C.is_helper_change(trip) else W.window(db, trip),
        "current": C.current_values(db, trip),
        "pending_correction_id": pending[0] if pending else None,
        "options": {
            "drivers": [{"id": d.id, "label": display_name(d)} for d in drivers],
            "helpers": [{"id": h.id, "label": f"{h.first_name} {h.last_name}"} for h in helpers],
            "vehicles": [
                {"id": v.id, "label": " - ".join(dict.fromkeys(filter(None, [v.unit_code, v.plate_number])))}
                for v in vehicles
            ],
        },
    }


class CorrectionPayload(BaseModel):
    trip_id: int
    reason: str
    # Only the fields being corrected (see app/services/trip_corrections.FIELDS).
    changes: dict


def _check_requester(db: Session, user: User, trip: Trip) -> None:
    """Trip Corrections requesters; for a helper change on the road also
    anyone with Trip Dashboard access."""
    if _can(db, user, REQUESTER_ROLES, REQUESTER_KEY):
        return
    if C.is_helper_change(trip) and _can(db, user, DASHBOARD_ROLES, DASHBOARD_KEY):
        return
    raise HTTPException(status_code=403, detail="You don't have access to request trip corrections.")


def _check_helpers(db: Session, trip: Trip, helper_ids: list, user: User) -> None:
    """Test-applies a helper change (rolled back): helper busy on another
    trip, too many helpers ... show now, not on approval."""
    from app.api.admin.trips import set_trip_helpers

    savepoint = db.begin_nested()
    try:
        set_trip_helpers(db, trip, helper_ids, user)
    finally:
        savepoint.rollback()
    db.expire_all()


@router.post("")
def request_correction(
    payload: CorrectionPayload,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    trip = db.get(Trip, payload.trip_id)
    if not trip:
        raise HTTPException(status_code=404, detail="Trip not found.")
    _check_requester(db, current_user, trip)
    ensure_trip(db, current_user, trip.id)
    C.check_correctable(db, trip)
    ensure_trip_open(db, trip, current_user, "file")
    reason = (payload.reason or "").strip()
    if not reason:
        raise HTTPException(status_code=400, detail="Enter why the trip needs correcting.")
    if (
        db.query(TripCorrection.id)
        .filter(TripCorrection.trip_id == trip.id, TripCorrection.status == "pending")
        .first()
    ):
        raise HTTPException(
            status_code=400,
            detail="This trip already has a correction waiting for approval.",
        )
    changes = C.changes_only(db, trip, payload.changes or {})
    if not changes:
        raise HTTPException(status_code=400, detail="Nothing was changed.")
    if changes.get("driver_id"):
        picked = db.get(User, changes["driver_id"])
        if picked:
            ensure_driver(db, current_user, picked)
    warnings: list = []
    chain: list[int] = []
    if C.is_helper_change(trip):
        if set(changes) != {"helper_ids"}:
            raise HTTPException(
                status_code=400,
                detail="A trip on the road can only have its helpers corrected.",
            )
        original = {"helper_ids": C.current_values(db, trip)["helper_ids"]}
        _check_helpers(db, trip, changes["helper_ids"], current_user)
        driver = trip.driver
        chain = resolve_chain(db, driver.employee if driver else None, driver, KIND) if driver else []
    else:
        original = C.dry_run(db, trip, changes, warnings)
    if warnings:
        # Shown to Finance with the request (e.g. the rate was kept).
        reason = f"{reason}\n[Note: {'; '.join(warnings)}]"

    correction = TripCorrection(
        trip_id=trip.id,
        status="pending",
        reason=reason[:2000],
        requested=json.dumps(changes),
        original=json.dumps(original),
        requested_by_user_id=current_user.id,
        requested_at=datetime.utcnow(),
        approval_chain=dump_chain(chain),
        approval_step=0,
        approval_log=append_log(None, current_user, "filed", reason[:300]) if chain else None,
    )
    db.add(correction)
    db.commit()
    if chain:
        first = db.get(User, chain[0])
        sent_to = f"{display_name(first) if first else 'the head'} (Org Chart)"
    else:
        sent_to = "Finance"
    return {
        "id": correction.id,
        "message": f"Correction sent to {sent_to} for approval."
        + (f" Note: {'; '.join(warnings)}" if warnings else ""),
        "warnings": warnings,
    }


def _get_pending(db: Session, correction_id: int) -> TripCorrection:
    c = db.get(TripCorrection, correction_id)
    if not c:
        raise HTTPException(status_code=404, detail="Correction not found.")
    if c.status != "pending":
        raise HTTPException(status_code=400, detail="This correction was already decided.")
    return c


@router.post("/{correction_id}/approve")
def approve_correction(
    correction_id: int,
    note: str | None = Body(None, embed=True),
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Applies the correction to the trip; its replaced values are kept.
    A helper change with an Org Chart chain passes to the next head first."""
    c = _get_pending(db, correction_id)
    if not _can_decide(db, current_user, c):
        raise HTTPException(status_code=403, detail="It isn't your turn to approve this.")
    trip = db.get(Trip, c.trip_id)
    ensure_trip_open(db, trip, current_user, "approve")
    changes = json.loads(c.requested)
    note = (note or "").strip() or None

    if c.approval_chain:
        chain = _chain(c)
        acting, skipped = acting_index(db, chain, c.approval_step, current_user.id)
        c.approval_log = log_skipped(db, c.approval_log, chain, skipped)
        c.approval_log = append_log(c.approval_log, current_user, "approved", note)
        if acting is not None and acting < len(chain) - 1:
            c.approval_step = acting + 1
            db.commit()
            nxt = db.get(User, chain[acting + 1])
            return {"message": f"Approved -- passed to {display_name(nxt) if nxt else 'the next head'}."}
        if acting is not None:
            c.approval_step = acting

    if trip.status in (TripStatus.ASSIGNED, TripStatus.ACTIVE):
        # Still on the road: helpers only, with the dispatch rules.
        from app.api.admin.trips import set_trip_helpers

        if set(changes) != {"helper_ids"}:
            raise HTTPException(status_code=400, detail="Only helpers change on a trip on the road.")
        before = C.current_values(db, trip)["helper_ids"]
        if sorted(before) != sorted(changes["helper_ids"]):
            set_trip_helpers(
                db, trip, changes["helper_ids"], current_user,
                c.reason, label=f"Helper change #{c.id} approved",
            )
        c.original = json.dumps({"helper_ids": before})
    else:
        C.check_correctable(db, trip, "approve")
        c.original = json.dumps(C.apply(db, trip, changes))
    c.status = "approved"
    c.decided_by_user_id = current_user.id
    c.decided_at = datetime.utcnow()
    c.decision_note = note
    db.add(
        TripBypassLog(
            trip_id=trip.id,
            action="correction",
            performed_by_user_id=current_user.id,
            reason=(
                f"Correction #{c.id} approved: "
                + ", ".join(C.FIELD_LABELS.get(f, f) for f in changes)
                + f". {c.reason}"
            )[:2000],
        )
    )
    db.commit()
    return {"message": "Correction approved and applied to the trip."}


@router.post("/{correction_id}/reject")
def reject_correction(
    correction_id: int,
    note: str = Body(..., embed=True),
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    c = _get_pending(db, correction_id)
    if not _can_decide(db, current_user, c):
        raise HTTPException(status_code=403, detail="It isn't your turn to decide this.")
    note = (note or "").strip()
    if not note:
        raise HTTPException(status_code=400, detail="Enter why it's rejected.")
    if c.approval_chain:
        chain = _chain(c)
        _, skipped = acting_index(db, chain, c.approval_step, current_user.id)
        c.approval_log = log_skipped(db, c.approval_log, chain, skipped)
        c.approval_log = append_log(c.approval_log, current_user, "rejected", note)
    c.status = "rejected"
    c.decided_by_user_id = current_user.id
    c.decided_at = datetime.utcnow()
    c.decision_note = note[:2000]
    db.commit()
    return {"message": "Correction rejected. The trip wasn't changed."}


@router.post("/{correction_id}/cancel")
def cancel_correction(
    correction_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """The requester (or a superadmin) withdraws a pending correction."""
    c = _get_pending(db, correction_id)
    if c.requested_by_user_id != current_user.id and _role(current_user) != "superadmin":
        raise HTTPException(status_code=403, detail="Only the requester can cancel it.")
    c.status = "cancelled"
    c.decided_by_user_id = current_user.id
    c.decided_at = datetime.utcnow()
    db.commit()
    return {"message": "Correction cancelled."}


@router.get("/helper-changes/for-me")
def helper_changes_for_me(
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Approvals -> Trip Helper Change: pending helper changes whose turn
    is mine (superadmin: every pending one)."""
    rows = (
        db.query(TripCorrection)
        .options(
            joinedload(TripCorrection.trip).joinedload(Trip.driver).joinedload(User.employee),
            joinedload(TripCorrection.requested_by).joinedload(User.employee),
        )
        .filter(TripCorrection.status == "pending", TripCorrection.approval_chain.isnot(None))
        .order_by(TripCorrection.requested_at.asc())
        .all()
    )
    out = []
    for c in rows:
        if not _can_decide(db, current_user, c):
            continue
        out.append({**_serialize(db, c), "can_decide": True})
    return out


def corrected_trip_ids(db: Session, trip_ids) -> set[int]:
    """Trips with an approved correction (the "Corrected" badge)."""
    ids = [i for i in trip_ids if i]
    if not ids:
        return set()
    return {
        tid
        for (tid,) in db.query(TripCorrection.trip_id).filter(
            TripCorrection.trip_id.in_(ids), TripCorrection.status == "approved"
        )
    }
