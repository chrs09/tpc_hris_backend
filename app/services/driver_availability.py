"""Driver Availability (live board) and Daily Driver Monitoring.

Who: drivers (Driver role login, or a helper who drives) and helpers
(position HELPER, or "Also works as helper"), active only.

Availability now, first match wins:
  Leave     approved leave today                                (system)
  Hold      an unreleased DriverHold                            (Operations + HR)
  Active    checked out / on a trip in progress                 (system)
  Assigned  on a trip assigned in Dispatch, not started yet     (system)
  Absent    today's day check says Absent (waiting for HR, or confirmed)
  Available everyone else

Daily monitoring, per day: everyone expected that day (work days on a
trip-based schedule, or the day has times on a regular schedule; no
schedule = expected), minus approved leave and national non-working
holidays. "Checked out" = a trip that started that day (driver or helper).
After the cutoff (company setting, default 10:00), a person with no
check-out needs an Operations action: Absent / No load / Hold + reason,
which goes to HR: Confirm (verified only -- attendance isn't changed),
Return (back to Operations) or Incident (hold until resolved).

Hold blocks dispatch: check_trip_crew (app/services/user_roles.py) and the
dispatch pickers call blocked_ids().
"""

from datetime import date, datetime, time, timedelta

from sqlalchemy import func, or_
from sqlalchemy.orm import Session

from app.models.app_setting import AppSetting
from app.models.driver_monitoring import DriverDayCheck, DriverHold
from app.models.employees import Employee
from app.models.holiday import Holiday
from app.models.leave_request import LeaveRequest
from app.models.trip_helper import TripHelper
from app.models.trips import Trip, TripStatus
from app.models.user import User, UserRole
from app.services.hub_scope import in_groups, visible_trip_ids
from app.services.trip_payroll_service import now_ph, to_ph, to_utc

CUTOFF_SETTING = "driver_monitoring_cutoff"
DEFAULT_CUTOFF = "10:00"

# Org Chart: the page (Operations) and HR verification (per person).
PAGE_MODULE = "trip_management.driver_monitoring"
HR_MODULE = "trip_management.driver_monitoring_hr"

ACTIONS = {
    "absent": {
        "label": "Absent",
        "reasons": {"sick": "Sick", "emergency": "Emergency", "refusal": "Refusal", "others": "Others"},
    },
    "no_load": {
        "label": "No load",
        "reasons": {
            "late_arrival": "Driver late arrival",
            "no_load_cutoff": "No load cutoff",
            "no_load": "No load",
            "others": "Others",
        },
    },
    "hold": {
        "label": "Hold",
        "reasons": {
            "incident": "Incident",
            "license": "License issue",
            "management": "Management restriction",
            "others": "Others",
        },
    },
}
HOLD_REASONS = ACTIONS["hold"]["reasons"]

STATUSES = [
    ("available", "Available", "Eligible for assignment; no active trip, leave, absence or restriction."),
    ("assigned", "Assigned", "Trip assigned in Dispatch."),
    ("active", "Active", "Checked out / trip started."),
    ("hold", "Hold", "Incident, license issue or management restriction."),
    ("absent", "Absent", "No check-out by the cutoff, marked Absent by Operations."),
    ("leave", "Leave", "Approved leave."),
]

NON_WORKING_HOLIDAYS = ("regular", "special_non_working")
DAY_KEYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
DAY_NAMES = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")


def today_ph() -> date:
    return now_ph().date()


def cutoff_time(db: Session) -> time:
    row = db.query(AppSetting).filter(AppSetting.key == CUTOFF_SETTING).first()
    text = (row.value if row else None) or DEFAULT_CUTOFF
    try:
        hour, minute = (int(x) for x in text.split(":")[:2])
        return time(hour, minute)
    except (TypeError, ValueError):
        return time(10, 0)


def set_cutoff(db: Session, value: str) -> str:
    try:
        hour, minute = (int(x) for x in value.split(":")[:2])
        time(hour, minute)
    except (TypeError, ValueError):
        from fastapi import HTTPException

        raise HTTPException(status_code=400, detail="Give the cutoff as HH:MM, e.g. 10:00.")
    text = f"{hour:02d}:{minute:02d}"
    row = db.query(AppSetting).filter(AppSetting.key == CUTOFF_SETTING).first()
    if row:
        row.value = text
    else:
        db.add(AppSetting(key=CUTOFF_SETTING, value=text, description="Daily Driver Monitoring cutoff (HH:MM)"))
    return text


def past_cutoff(db: Session, day: date) -> bool:
    now = now_ph()
    if day < now.date():
        return True
    if day > now.date():
        return False
    return now.time() >= cutoff_time(db)


# ---------------------------------------------------------------- crew


def crew(db: Session) -> list[dict]:
    """[{employee, kind ("Driver" / "Helper"), user_id}] for active drivers
    and helpers, sorted by name."""
    driver_users = {
        u.employee_id: u.id
        for u in db.query(User).filter(
            User.role == UserRole.DRIVER, User.is_active.is_(True), User.employee_id.isnot(None)
        )
    }
    people = (
        db.query(Employee)
        .filter(
            Employee.is_active == 1,
            or_(
                Employee.id.in_(list(driver_users) or [0]),
                func.upper(Employee.position) == "HELPER",
                Employee.also_helper.is_(True),
            ),
        )
        .order_by(Employee.first_name.asc(), Employee.last_name.asc())
        .all()
    )
    # Logins for helpers too (a helper can drive as a relief driver).
    all_users = {
        u.employee_id: u.id
        for u in db.query(User).filter(User.employee_id.in_([p.id for p in people] or [0]))
    }
    return [
        {
            "employee": p,
            "kind": "Driver" if p.id in driver_users else "Helper",
            "user_id": driver_users.get(p.id) or all_users.get(p.id),
        }
        for p in people
    ]


def _name(employee) -> str:
    return f"{employee.first_name or ''} {employee.last_name or ''}".strip()


def on_leave(db: Session, employee_ids, day: date) -> set[int]:
    ids = [i for i in employee_ids if i]
    if not ids:
        return set()
    return {
        row[0]
        for row in db.query(LeaveRequest.employee_id).filter(
            LeaveRequest.employee_id.in_(ids),
            LeaveRequest.status == "approved",
            LeaveRequest.start_date <= day,
            LeaveRequest.end_date >= day,
        )
    }


def active_holds(db: Session, employee_ids=None) -> dict[int, DriverHold]:
    query = db.query(DriverHold).filter(DriverHold.released_at.is_(None))
    if employee_ids is not None:
        query = query.filter(DriverHold.employee_id.in_(list(employee_ids) or [0]))
    return {h.employee_id: h for h in query.order_by(DriverHold.started_at.asc())}


def blocked_ids(db: Session, employee_ids, day: date | None = None) -> dict[int, str]:
    """{employee_id: why} for people who can't be dispatched: on hold, or on
    approved leave today."""
    ids = [int(i) for i in employee_ids if i]
    if not ids:
        return {}
    out = {}
    for employee_id in on_leave(db, ids, day or today_ph()):
        out[employee_id] = "on approved leave today"
    for employee_id, hold in active_holds(db, ids).items():
        out[employee_id] = f"on hold ({HOLD_REASONS.get(hold.reason, hold.reason)})"
    return out


def _trips_now(db: Session, people: list[dict]) -> dict[int, tuple[str, Trip]]:
    """{employee_id: ("active" / "assigned", trip)} for trips assigned or in
    progress right now."""
    user_to_emp = {p["user_id"]: p["employee"].id for p in people if p["user_id"]}
    emp_ids = [p["employee"].id for p in people]
    out: dict[int, tuple[str, Trip]] = {}
    live = (TripStatus.ACTIVE, TripStatus.ASSIGNED)
    for trip in db.query(Trip).filter(Trip.status.in_(live), Trip.driver_id.in_(list(user_to_emp) or [0])):
        emp = user_to_emp[trip.driver_id]
        state = "active" if trip.status == TripStatus.ACTIVE else "assigned"
        if out.get(emp, ("",))[0] != "active":
            out[emp] = (state, trip)
    for helper_id, trip in (
        db.query(TripHelper.helper_id, Trip)
        .join(Trip, Trip.id == TripHelper.trip_id)
        .filter(TripHelper.helper_id.in_(emp_ids or [0]), Trip.status.in_(live))
    ):
        state = "active" if trip.status == TripStatus.ACTIVE else "assigned"
        if out.get(helper_id, ("",))[0] != "active":
            out[helper_id] = (state, trip)
    return out


def _trip_code(trip: Trip | None) -> str | None:
    if not trip:
        return None
    return getattr(trip, "trip_code", None) or trip.ticket_no or f"#{trip.id}"


def _hide_other_trips(db: Session, rows: list[dict], allowed: set[str] | None) -> None:
    """No link to a trip outside the viewer's groups (e.g. a CDC helper
    riding a wing van); the person still shows as out."""
    if allowed is None:
        return
    seen = visible_trip_ids(db, [r["trip_id"] for r in rows], allowed)
    for row in rows:
        if row["trip_id"] and row["trip_id"] not in seen:
            row["trip_id"] = None


def availability(db: Session, allowed: set[str] | None = None) -> dict:
    people = [p for p in crew(db) if in_groups(p["employee"], allowed)]
    ids = [p["employee"].id for p in people]
    today = today_ph()
    leave = on_leave(db, ids, today)
    holds = active_holds(db, ids)
    trips = _trips_now(db, people)
    absent = {
        c.employee_id: c
        for c in db.query(DriverDayCheck).filter(
            DriverDayCheck.day == today,
            DriverDayCheck.employee_id.in_(ids or [0]),
            DriverDayCheck.action == "absent",
            DriverDayCheck.status.in_(("for_hr", "confirmed")),
        )
    }
    rows = []
    for p in people:
        emp = p["employee"]
        status, note, trip = "available", None, None
        if emp.id in leave:
            status, note = "leave", "Approved leave"
        elif emp.id in holds:
            hold = holds[emp.id]
            status = "hold"
            note = HOLD_REASONS.get(hold.reason, hold.reason) + (f": {hold.note}" if hold.note else "")
        elif emp.id in trips:
            status, trip = trips[emp.id]
            note = f"Trip {_trip_code(trip)}"
        elif emp.id in absent:
            check = absent[emp.id]
            status = "absent"
            note = ACTIONS["absent"]["reasons"].get(check.reason, check.reason) + (
                " · confirmed by HR" if check.status == "confirmed" else " · waiting for HR"
            )
        rows.append(
            {
                "employee_id": emp.id,
                "name": _name(emp),
                "kind": p["kind"],
                "department": emp.department,
                "status": status,
                "note": note,
                "trip_id": trip.id if trip else None,
                "trip_code": _trip_code(trip),
                "hold_id": holds[emp.id].id if emp.id in holds else None,
            }
        )
    _hide_other_trips(db, rows, allowed)
    counts = {key: 0 for key, _, _ in STATUSES}
    for row in rows:
        counts[row["status"]] += 1
    return {
        "statuses": [{"key": k, "label": label, "meaning": m} for k, label, m in STATUSES],
        "counts": counts,
        "people": rows,
    }


# ------------------------------------------------------- daily monitoring


def expected_on(employee: Employee, day: date) -> bool:
    template = getattr(employee, "schedule_template", None)
    if not template:
        return True
    weekday = day.weekday()
    if getattr(template, "is_trip_based", False):
        days = {d.strip().lower()[:3] for d in (template.work_days or "").split(",") if d.strip()}
        return not days or DAY_KEYS[weekday] in days
    return getattr(template, f"{DAY_NAMES[weekday]}_in", None) is not None


def _holiday(db: Session, day: date) -> str | None:
    row = (
        db.query(Holiday)
        .filter(
            Holiday.is_active.is_(True),
            Holiday.scope == "national",
            Holiday.holiday_type.in_(NON_WORKING_HOLIDAYS),
            Holiday.holiday_date == day,
        )
        .first()
    )
    return (row.holiday_name or "Holiday") if row else None


def checked_out_on(db: Session, people: list[dict], day: date) -> dict[int, Trip]:
    """{employee_id: first trip} for trips that started (checked out) that
    day, as driver or helper."""
    start = to_utc(datetime.combine(day, time.min))
    end = start + timedelta(days=1)
    started = (
        Trip.start_time >= start,
        Trip.start_time < end,
        Trip.status.notin_((TripStatus.ASSIGNED, TripStatus.CANCELLED)),
    )
    user_to_emp = {p["user_id"]: p["employee"].id for p in people if p["user_id"]}
    emp_ids = [p["employee"].id for p in people]
    out: dict[int, Trip] = {}
    for trip in (
        db.query(Trip)
        .filter(Trip.driver_id.in_(list(user_to_emp) or [0]), *started)
        .order_by(Trip.start_time.asc())
    ):
        out.setdefault(user_to_emp[trip.driver_id], trip)
    for helper_id, trip in (
        db.query(TripHelper.helper_id, Trip)
        .join(Trip, Trip.id == TripHelper.trip_id)
        .filter(TripHelper.helper_id.in_(emp_ids or [0]), *started)
        .order_by(Trip.start_time.asc())
    ):
        out.setdefault(helper_id, trip)
    return out


def check_row(check: DriverDayCheck | None) -> dict | None:
    if not check:
        return None
    from app.utils.user_display import display_name

    action = ACTIONS.get(check.action, {})
    return {
        "id": check.id,
        "action": check.action,
        "action_label": action.get("label", check.action),
        "reason": check.reason,
        "reason_label": action.get("reasons", {}).get(check.reason, check.reason),
        "reason_note": check.reason_note,
        "ops_by": display_name(check.ops_by) if check.ops_by else None,
        "ops_at": check.ops_at.isoformat() + "Z" if check.ops_at else None,
        "status": check.status,
        "hr_note": check.hr_note,
        "hr_by": display_name(check.hr_by) if check.hr_by else None,
        "hr_at": check.hr_at.isoformat() + "Z" if check.hr_at else None,
        "hold_id": check.hold_id,
        "incident_id": check.incident_id,
    }


def daily(db: Session, day: date, allowed: set[str] | None = None) -> dict:
    people = [p for p in crew(db) if in_groups(p["employee"], allowed)]
    ids = [p["employee"].id for p in people]
    leave = on_leave(db, ids, day)
    holiday = _holiday(db, day)
    out_trips = checked_out_on(db, people, day)
    now_trips = _trips_now(db, people) if day == today_ph() else {}
    holds = active_holds(db, ids)
    checks = {
        c.employee_id: c
        for c in db.query(DriverDayCheck).filter(DriverDayCheck.day == day, DriverDayCheck.employee_id.in_(ids or [0]))
    }
    late = past_cutoff(db, day)
    rows = []
    for p in people:
        emp = p["employee"]
        check = checks.get(emp.id)
        if emp.date_hired and emp.date_hired > day:
            continue
        if emp.id in out_trips:
            activity, trip = "checked_out", out_trips[emp.id]
        elif emp.id in leave:
            activity, trip = "leave", None
        elif not expected_on(emp, day) or holiday:
            if not check:
                continue  # not working that day
            activity, trip = "no_check_out", None
        else:
            activity, trip = "no_check_out", None
            if emp.id in now_trips and now_trips[emp.id][0] == "assigned":
                activity, trip = "assigned", now_trips[emp.id][1]
        needs_action = activity in ("no_check_out", "assigned") and late and (
            not check or check.status == "returned"
        )
        rows.append(
            {
                "employee_id": emp.id,
                "name": _name(emp),
                "kind": p["kind"],
                "department": emp.department,
                "activity": activity,
                "trip_id": trip.id if trip else None,
                "trip_code": _trip_code(trip),
                "checked_out_at": (to_ph(trip.start_time).isoformat() if trip and activity == "checked_out" else None),
                "on_hold": emp.id in holds,
                "needs_action": needs_action,
                "check": check_row(check),
            }
        )
    _hide_other_trips(db, rows, allowed)
    order = {"no_check_out": 0, "assigned": 1, "leave": 2, "checked_out": 3}
    rows.sort(key=lambda r: (not r["needs_action"], order.get(r["activity"], 9), r["name"]))
    return {
        "day": day.isoformat(),
        "today": today_ph().isoformat(),
        "cutoff": cutoff_time(db).strftime("%H:%M"),
        "past_cutoff": late,
        "holiday": holiday,
        "actions": [
            {"key": k, "label": v["label"], "reasons": [{"key": rk, "label": rl} for rk, rl in v["reasons"].items()]}
            for k, v in ACTIONS.items()
        ],
        "summary": {
            "expected": len(rows),
            "checked_out": sum(1 for r in rows if r["activity"] == "checked_out"),
            "no_check_out": sum(1 for r in rows if r["activity"] in ("no_check_out", "assigned")),
            "leave": sum(1 for r in rows if r["activity"] == "leave"),
            "needs_action": sum(1 for r in rows if r["needs_action"]),
            "for_hr": sum(1 for r in rows if r["check"] and r["check"]["status"] == "for_hr"),
        },
        "people": rows,
    }
