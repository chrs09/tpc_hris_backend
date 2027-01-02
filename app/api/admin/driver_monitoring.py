# app/api/admin/driver_monitoring.py
#
# Trip Management -> Driver Monitoring: the Driver Availability board,
# Daily Driver Monitoring (Operations acts on no check-out, HR verifies),
# holds and incidents. Rules: app/services/driver_availability.py.
#
# Who:
# - Operations: Org Chart tick trip_management.driver_monitoring (or
#   coordinator_admin / superadmin) -- act on no check-out, place / release
#   holds, record incidents.
# - HR: per-person tick trip_management.driver_monitoring_hr (or
#   superadmin) -- Confirm / Return / Incident on Operations' actions.

from datetime import date, datetime
from decimal import Decimal

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel
from sqlalchemy.orm import Session, joinedload

from app.core.database import get_db
from app.core.dependencies import get_current_user, has_editable_grant, require_role_or_module
from app.models.driver_monitoring import DriverDayCheck, DriverHold, DriverIncident
from app.models.employees import Employee
from app.models.trip_helper import TripHelper
from app.models.trips import Trip, TripStatus
from app.models.user import User
from app.services import driver_availability as da
from app.services.hub_scope import (
    allowed_trip_groups,
    ensure_employee,
    ensure_trip,
    in_groups,
    scope_trips,
)
from app.services.trip_payroll_service import to_ph
from app.utils.user_display import display_name

router = APIRouter(prefix="/admin/driver-monitoring", tags=["Driver Monitoring"])


def _role(user) -> str:
    return getattr(user.role, "value", user.role) or ""


_page_access = require_role_or_module(roles=["coordinator_admin"], module_key=da.PAGE_MODULE)


class _Method:
    def __init__(self, method):
        self.method = method


def _has_page(db: Session, user, edit: bool) -> bool:
    """The Driver Monitoring page on the Org Chart (or coordinator_admin /
    superadmin). edit=True also needs "Can edit"."""
    try:
        _page_access(_Method("POST" if edit else "GET"), user, db)
        return True
    except HTTPException:
        return False


def is_ops(db: Session, user) -> bool:
    return _has_page(db, user, edit=True)


def is_hr(db: Session, user) -> bool:
    return has_editable_grant(db, user, [da.HR_MODULE])


def _can_view(db: Session, user) -> bool:
    return _has_page(db, user, edit=False) or is_hr(db, user)


def _require_view(db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    if not _can_view(db, user):
        raise HTTPException(status_code=403, detail="You don't have access to Driver Monitoring.")
    return user


def _ensure_ops(db, user):
    if not is_ops(db, user):
        raise HTTPException(status_code=403, detail="Only Operations (Driver Monitoring on the Org Chart) can do this.")


def _ensure_hr(db, user):
    if not is_hr(db, user):
        raise HTTPException(
            status_code=403,
            detail="You need Trip Management -> Driver Monitoring -> HR verification on the Org Chart.",
        )


def _ensure_ops_or_hr(db, user):
    if not (is_ops(db, user) or is_hr(db, user)):
        raise HTTPException(status_code=403, detail="Only Operations or HR can do this.")


def _employee(db, employee_id, user) -> Employee:
    emp = db.query(Employee).filter(Employee.id == employee_id).first()
    if not emp:
        raise HTTPException(status_code=404, detail="Employee not found.")
    ensure_employee(db, user, emp.id)
    return emp


def _money(value):
    return None if value is None else float(value)


def _iso(value):
    return value.isoformat() + "Z" if value else None


def _place_hold(db, employee_id, reason, note, user, incident_id=None) -> DriverHold:
    existing = da.active_holds(db, [employee_id]).get(employee_id)
    if existing:
        if incident_id and not existing.incident_id:
            existing.incident_id = incident_id
        return existing
    hold = DriverHold(
        employee_id=employee_id,
        reason=reason,
        note=(note or "").strip() or None,
        started_by_user_id=user.id,
        incident_id=incident_id,
    )
    db.add(hold)
    db.flush()
    return hold


def _me(db, user) -> dict:
    return {"is_ops": is_ops(db, user), "is_hr": is_hr(db, user), "is_superadmin": _role(user) == "superadmin"}


# ------------------------------------------------------------ availability


@router.get("/availability")
def get_availability(db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    """The board on Trip Dispatch and Driver Monitoring. Dispatchers see it
    too (they pick drivers from it)."""
    from app.api.driver.trips import _can_dispatch

    if not (_can_view(db, user) or _can_dispatch(db, user)):
        raise HTTPException(status_code=403, detail="You don't have access to Driver Availability.")
    return da.availability(db, allowed_trip_groups(db, user))


# --------------------------------------------------------------- daily


@router.get("/daily")
def get_daily(
    day: date | None = Query(None),
    db: Session = Depends(get_db),
    user: User = Depends(_require_view),
):
    data = da.daily(db, day or da.today_ph(), allowed_trip_groups(db, user))
    data["me"] = _me(db, user)
    return data


class OpsActionIn(BaseModel):
    day: date
    action: str
    reason: str
    note: str | None = None


@router.post("/daily/{employee_id}")
def ops_action(
    employee_id: int,
    payload: OpsActionIn,
    db: Session = Depends(get_db),
    user: User = Depends(_require_view),
):
    """Operations: Absent / No load / Hold + reason for someone with no
    check-out. Goes to HR for verification."""
    _ensure_ops(db, user)
    emp = _employee(db, employee_id, user)
    if payload.day > da.today_ph():
        raise HTTPException(status_code=400, detail="That day hasn't come yet.")
    action = da.ACTIONS.get(payload.action)
    if not action:
        raise HTTPException(status_code=400, detail="Pick Absent, No load or Hold.")
    if payload.reason not in action["reasons"]:
        raise HTTPException(status_code=400, detail="Pick a reason.")
    note = (payload.note or "").strip()
    # A note is required on every action (what happened, for HR).
    if not note:
        raise HTTPException(
            status_code=400,
            detail="Say what the other reason is." if payload.reason == "others" else "Add a note.",
        )

    people = [p for p in da.crew(db) if p["employee"].id == emp.id]
    if not people:
        raise HTTPException(status_code=400, detail="Only drivers and helpers are monitored.")
    if da.checked_out_on(db, people, payload.day).get(emp.id):
        raise HTTPException(status_code=400, detail=f"{emp.first_name} checked out that day.")

    check = (
        db.query(DriverDayCheck)
        .filter(DriverDayCheck.employee_id == emp.id, DriverDayCheck.day == payload.day)
        .with_for_update()
        .first()
    )
    if check and check.status in ("confirmed", "incident"):
        raise HTTPException(status_code=400, detail="HR already verified this day.")
    if not check:
        check = DriverDayCheck(employee_id=emp.id, day=payload.day)
        db.add(check)
    check.action = payload.action
    check.reason = payload.reason
    check.reason_note = note or None
    check.ops_by_user_id = user.id
    check.ops_at = datetime.utcnow()
    check.status = "for_hr"
    check.hr_note = None
    check.hr_by_user_id = None
    check.hr_at = None
    if payload.action == "hold":
        hold_reason = payload.reason if payload.reason in da.HOLD_REASONS else "others"
        check.hold_id = _place_hold(db, emp.id, hold_reason, note, user).id
    db.commit()
    db.refresh(check)
    return {"message": "Sent to HR for verification.", "check": da.check_row(check)}


class IncidentIn(BaseModel):
    employee_id: int | None = None
    incident_date: date | None = None
    plate_number: str | None = None
    trip_id: int | None = None
    particulars: str | None = None
    estimated_damage: float | None = None
    actual_damage: float | None = None
    hold: bool = True


class HrDecisionIn(BaseModel):
    decision: str  # confirm / return / incident
    note: str | None = None
    incident: IncidentIn | None = None


def _new_incident(db, employee_id, data: IncidentIn, user) -> DriverIncident:
    particulars = (data.particulars or "").strip()
    if not particulars:
        raise HTTPException(status_code=400, detail="Describe what happened (particulars).")
    if not data.incident_date:
        raise HTTPException(status_code=400, detail="Give the date of the incident.")
    for value in (data.estimated_damage, data.actual_damage):
        if value is not None and value < 0:
            raise HTTPException(status_code=400, detail="Damage can't be negative.")
    incident = DriverIncident(
        employee_id=employee_id,
        incident_date=data.incident_date,
        plate_number=(data.plate_number or "").strip().upper() or None,
        trip_id=data.trip_id or None,
        particulars=particulars,
        estimated_damage=data.estimated_damage,
        actual_damage=data.actual_damage,
        created_by_user_id=user.id,
    )
    db.add(incident)
    db.flush()
    if data.hold:
        _place_hold(db, employee_id, "incident", particulars[:200], user, incident_id=incident.id)
    return incident


@router.post("/checks/{check_id}/hr")
def hr_decision(
    check_id: int,
    payload: HrDecisionIn,
    db: Session = Depends(get_db),
    user: User = Depends(_require_view),
):
    """HR: Confirm (verified only -- attendance isn't changed), Return (back
    to Operations, with a reason) or Incident (incident record + hold)."""
    _ensure_hr(db, user)
    check = db.query(DriverDayCheck).filter(DriverDayCheck.id == check_id).with_for_update().first()
    if not check:
        raise HTTPException(status_code=404, detail="Not found.")
    ensure_employee(db, user, check.employee_id)
    if check.status != "for_hr":
        raise HTTPException(status_code=400, detail="This one isn't waiting for HR.")
    note = (payload.note or "").strip()
    if payload.decision == "confirm":
        check.status = "confirmed"
    elif payload.decision == "return":
        if not note:
            raise HTTPException(status_code=400, detail="Say why it's returned.")
        check.status = "returned"
    elif payload.decision == "incident":
        data = payload.incident or IncidentIn()
        data.incident_date = data.incident_date or check.day
        incident = _new_incident(db, check.employee_id, data, user)
        check.incident_id = incident.id
        hold = da.active_holds(db, [check.employee_id]).get(check.employee_id)
        if hold:
            check.hold_id = hold.id
        check.status = "incident"
    else:
        raise HTTPException(status_code=400, detail="Pick Confirm, Return or Incident.")
    check.hr_note = note or None
    check.hr_by_user_id = user.id
    check.hr_at = datetime.utcnow()
    db.commit()
    db.refresh(check)
    return {"message": "Saved.", "check": da.check_row(check)}


@router.get("/waiting")
def waiting_for_hr(db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    """The bell: Operations' actions waiting for HR (HR verifiers only)."""
    if not is_hr(db, user):
        return []
    rows = (
        db.query(DriverDayCheck)
        .options(joinedload(DriverDayCheck.employee))
        .filter(DriverDayCheck.status == "for_hr")
        .order_by(DriverDayCheck.day.asc(), DriverDayCheck.ops_at.asc())
        .limit(100)
        .all()
    )
    allowed = allowed_trip_groups(db, user)
    out = []
    for c in rows:
        if not in_groups(c.employee, allowed):
            continue
        action = da.ACTIONS.get(c.action, {})
        name = f"{c.employee.first_name} {c.employee.last_name}" if c.employee else "A driver"
        out.append(
            {
                "id": c.id,
                "day": c.day.isoformat(),
                "message": f"{name} -- {action.get('label', c.action)} ({action.get('reasons', {}).get(c.reason, c.reason)}) on {c.day:%b %d}",
                "since": _iso(c.ops_at),
            }
        )
    return out


# --------------------------------------------------------------- holds


def _hold_row(h: DriverHold) -> dict:
    return {
        "id": h.id,
        "employee_id": h.employee_id,
        "name": f"{h.employee.first_name} {h.employee.last_name}" if h.employee else None,
        "reason": h.reason,
        "reason_label": da.HOLD_REASONS.get(h.reason, h.reason),
        "note": h.note,
        "started_by": display_name(h.started_by) if h.started_by else None,
        "started_at": _iso(h.started_at),
        "released_by": display_name(h.released_by) if h.released_by else None,
        "released_at": _iso(h.released_at),
        "release_note": h.release_note,
        "incident_id": h.incident_id,
    }


@router.get("/holds")
def list_holds(
    active: bool = Query(True),
    db: Session = Depends(get_db),
    user: User = Depends(_require_view),
):
    query = db.query(DriverHold).options(
        joinedload(DriverHold.employee), joinedload(DriverHold.started_by), joinedload(DriverHold.released_by)
    )
    if active:
        query = query.filter(DriverHold.released_at.is_(None))
    else:
        query = query.filter(DriverHold.released_at.isnot(None))
    allowed = allowed_trip_groups(db, user)
    rows = [h for h in query.order_by(DriverHold.started_at.desc()) if in_groups(h.employee, allowed)]
    return [_hold_row(h) for h in rows[:200]]


class HoldIn(BaseModel):
    employee_id: int
    reason: str
    note: str | None = None


@router.post("/holds")
def place_hold(payload: HoldIn, db: Session = Depends(get_db), user: User = Depends(_require_view)):
    _ensure_ops_or_hr(db, user)
    emp = _employee(db, payload.employee_id, user)
    if payload.reason not in da.HOLD_REASONS:
        raise HTTPException(status_code=400, detail="Pick a hold reason.")
    if payload.reason == "others" and not (payload.note or "").strip():
        raise HTTPException(status_code=400, detail="Say why they're on hold.")
    if da.active_holds(db, [emp.id]).get(emp.id):
        raise HTTPException(status_code=400, detail=f"{emp.first_name} is already on hold.")
    hold = _place_hold(db, emp.id, payload.reason, payload.note, user)
    db.commit()
    db.refresh(hold)
    return {"message": f"{emp.first_name} is on hold and can't be dispatched.", "hold": _hold_row(hold)}


class ReleaseIn(BaseModel):
    note: str | None = None


@router.post("/holds/{hold_id}/release")
def release_hold(hold_id: int, payload: ReleaseIn, db: Session = Depends(get_db), user: User = Depends(_require_view)):
    """Can drive again. An open incident stays open (damage, charges)."""
    _ensure_ops_or_hr(db, user)
    hold = db.query(DriverHold).filter(DriverHold.id == hold_id).with_for_update().first()
    if not hold:
        raise HTTPException(status_code=404, detail="Not found.")
    ensure_employee(db, user, hold.employee_id)
    if hold.released_at:
        raise HTTPException(status_code=400, detail="Already released.")
    hold.released_at = datetime.utcnow()
    hold.released_by_user_id = user.id
    hold.release_note = (payload.note or "").strip() or None
    db.commit()
    return {"message": "Released. They can be dispatched again."}


# ------------------------------------------------------------ incidents


def _incident_row(i: DriverIncident) -> dict:
    return {
        "id": i.id,
        "employee_id": i.employee_id,
        "name": f"{i.employee.first_name} {i.employee.last_name}" if i.employee else None,
        "incident_date": i.incident_date.isoformat() if i.incident_date else None,
        "plate_number": i.plate_number,
        "trip_id": i.trip_id,
        "trip_code": (i.trip.trip_code or i.trip.ticket_no) if i.trip else None,
        "particulars": i.particulars,
        "estimated_damage": _money(i.estimated_damage),
        "actual_damage": _money(i.actual_damage),
        "status": i.status,
        "resolution_note": i.resolution_note,
        "trip_charge_id": i.trip_charge_id,
        "created_by": display_name(i.created_by) if i.created_by else None,
        "created_at": _iso(i.created_at),
        "resolved_by": display_name(i.resolved_by) if i.resolved_by else None,
        "resolved_at": _iso(i.resolved_at),
    }


@router.get("/incidents")
def list_incidents(
    status: str | None = Query(None),
    db: Session = Depends(get_db),
    user: User = Depends(_require_view),
):
    query = db.query(DriverIncident).options(
        joinedload(DriverIncident.employee),
        joinedload(DriverIncident.trip),
        joinedload(DriverIncident.created_by),
        joinedload(DriverIncident.resolved_by),
    )
    if status:
        query = query.filter(DriverIncident.status == status)
    allowed = allowed_trip_groups(db, user)
    rows = [
        r
        for r in query.order_by(DriverIncident.incident_date.desc(), DriverIncident.id.desc())
        if in_groups(r.employee, allowed)
    ][:300]
    holds = da.active_holds(db, [r.employee_id for r in rows])
    out = []
    for r in rows:
        row = _incident_row(r)
        hold = holds.get(r.employee_id)
        row["on_hold"] = bool(hold)
        row["hold_id"] = hold.id if hold else None
        out.append(row)
    return out


@router.post("/incidents")
def create_incident(payload: IncidentIn, db: Session = Depends(get_db), user: User = Depends(_require_view)):
    _ensure_ops_or_hr(db, user)
    if not payload.employee_id:
        raise HTTPException(status_code=400, detail="Pick the driver or helper.")
    _employee(db, payload.employee_id, user)
    ensure_trip(db, user, payload.trip_id)
    incident = _new_incident(db, payload.employee_id, payload, user)
    db.commit()
    db.refresh(incident)
    return {"message": "Incident recorded.", "incident": _incident_row(incident)}


@router.patch("/incidents/{incident_id}")
def update_incident(
    incident_id: int, payload: IncidentIn, db: Session = Depends(get_db), user: User = Depends(_require_view)
):
    """Fill the actual damage later, or correct the details."""
    _ensure_ops_or_hr(db, user)
    incident = db.query(DriverIncident).filter(DriverIncident.id == incident_id).first()
    if not incident:
        raise HTTPException(status_code=404, detail="Not found.")
    ensure_employee(db, user, incident.employee_id)
    data = payload.model_dump(exclude_unset=True)
    ensure_trip(db, user, data.get("trip_id"))
    for key in ("estimated_damage", "actual_damage"):
        if key in data and data[key] is not None and data[key] < 0:
            raise HTTPException(status_code=400, detail="Damage can't be negative.")
    if "particulars" in data and not (data["particulars"] or "").strip():
        raise HTTPException(status_code=400, detail="Particulars can't be empty.")
    for key in ("incident_date", "plate_number", "trip_id", "particulars", "estimated_damage", "actual_damage"):
        if key in data:
            value = data[key]
            if key == "plate_number":
                value = (value or "").strip().upper() or None
            if key == "trip_id":
                value = value or None
            setattr(incident, key, value)
    db.commit()
    db.refresh(incident)
    return {"message": "Saved.", "incident": _incident_row(incident)}


class ResolveIn(BaseModel):
    note: str | None = None
    release_hold: bool = True


@router.post("/incidents/{incident_id}/resolve")
def resolve_incident(
    incident_id: int, payload: ResolveIn, db: Session = Depends(get_db), user: User = Depends(_require_view)
):
    _ensure_ops_or_hr(db, user)
    incident = db.query(DriverIncident).filter(DriverIncident.id == incident_id).first()
    if not incident:
        raise HTTPException(status_code=404, detail="Not found.")
    ensure_employee(db, user, incident.employee_id)
    if incident.status == "resolved":
        raise HTTPException(status_code=400, detail="Already resolved.")
    incident.status = "resolved"
    incident.resolution_note = (payload.note or "").strip() or None
    incident.resolved_by_user_id = user.id
    incident.resolved_at = datetime.utcnow()
    if payload.release_hold:
        hold = da.active_holds(db, [incident.employee_id]).get(incident.employee_id)
        if hold:
            hold.released_at = datetime.utcnow()
            hold.released_by_user_id = user.id
            hold.release_note = f"Incident #{incident.id} resolved." + (
                f" {incident.resolution_note}" if incident.resolution_note else ""
            )
    db.commit()
    return {"message": "Resolved."}


@router.post("/incidents/{incident_id}/charge")
def route_to_charges(incident_id: int, db: Session = Depends(get_db), user: User = Depends(_require_view)):
    """Starts an accident charge in Trip Charges (status Recorded) from the
    incident. Who pays what is filled there, as usual."""
    from app.api.admin.trip_charges import _log
    from app.models.trip_charge import TripCharge

    _ensure_ops_or_hr(db, user)
    incident = db.query(DriverIncident).filter(DriverIncident.id == incident_id).with_for_update().first()
    if not incident:
        raise HTTPException(status_code=404, detail="Not found.")
    ensure_employee(db, user, incident.employee_id)
    if incident.trip_charge_id:
        raise HTTPException(status_code=400, detail="Already in Trip Charges.")
    if not incident.trip_id:
        raise HTTPException(status_code=400, detail="Pick the trip first -- a trip charge belongs to a trip.")
    from app.services.closing_period import ensure_open

    ensure_open(db, incident.incident_date, "a trip charge")
    damage = incident.actual_damage if incident.actual_damage is not None else incident.estimated_damage
    charge = TripCharge(
        charge_type="accident",
        status="recorded",
        trip_id=incident.trip_id,
        incident_date=incident.incident_date,
        description=f"From driver incident #{incident.id}"
        + (f" ({incident.plate_number})" if incident.plate_number else "")
        + f": {incident.particulars}",
        total_amount=Decimal(str(damage or 0)),
        chargeable_amount=Decimal("0"),
        investigation_result="pending",
        created_by_user_id=user.id,
    )
    _log(charge, "recorded", user, f"Routed from Driver Monitoring incident #{incident.id}.")
    db.add(charge)
    db.flush()
    incident.trip_charge_id = charge.id
    db.commit()
    return {"message": "Sent to Trip Charges.", "trip_charge_id": charge.id}


@router.get("/recent-trips/{employee_id}")
def recent_trips(employee_id: int, db: Session = Depends(get_db), user: User = Depends(_require_view)):
    """The person's last trips, for picking the incident's trip and plate."""
    from app.models.vehicle_unit import VehicleUnit

    ensure_employee(db, user, employee_id)
    user_ids = [u.id for u in db.query(User.id).filter(User.employee_id == employee_id)]
    as_driver = db.query(Trip).filter(Trip.driver_id.in_(user_ids or [0]))
    as_helper = db.query(Trip).join(TripHelper, TripHelper.trip_id == Trip.id).filter(
        TripHelper.helper_id == employee_id
    )
    trips = (
        scope_trips(as_driver.union(as_helper), allowed_trip_groups(db, user))
        .filter(Trip.status != TripStatus.CANCELLED)
        .order_by(Trip.start_time.desc())
        .limit(20)
        .all()
    )
    plates = {
        u.id: u.plate_number
        for u in db.query(VehicleUnit).filter(VehicleUnit.id.in_([t.vehicle_unit_id for t in trips if t.vehicle_unit_id] or [0]))
    }
    return [
        {
            "id": t.id,
            "trip_code": t.trip_code or t.ticket_no or f"#{t.id}",
            "date": to_ph(t.start_time).date().isoformat() if t.start_time else None,
            "plate_number": plates.get(t.vehicle_unit_id),
        }
        for t in trips
    ]


# -------------------------------------------------------------- settings


class CutoffIn(BaseModel):
    cutoff: str


@router.put("/cutoff")
def put_cutoff(payload: CutoffIn, db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    if _role(user) != "superadmin":
        raise HTTPException(status_code=403, detail="Only a superadmin changes the cutoff.")
    value = da.set_cutoff(db, payload.cutoff)
    db.commit()
    return {"cutoff": value}
