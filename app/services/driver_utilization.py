"""Driver Utilization (HRIS): per driver / helper, for a month (or any
period up to a year).

Eligible working days, per person (same rules as Driver Availability):
  every day of the period up to today, from their hire date, that is a
  work day on their schedule (driver_availability.expected_on), minus
  national non-working holidays, approved leave and days on Hold.
  A day they actually had a trip always counts (even a rest day, a
  holiday or a leave day), so utilization never goes over 100%.

Each eligible day is one of:
  Trip day     a trip started that day (driver or helper; not cancelled
               and not merely assigned)
  Standby      no trip; Operations marked it "No load" on Daily Driver
               Monitoring (no load, late arrival, waiting for dispatch)
  Absent       no trip; marked Absent
  Unaccounted  no trip and nothing recorded -- not called idle

Utilization  = trip days / eligible days x 100
Productivity = completed trips / eligible days (trips finished by the
               driver: waiting for approval, in review, or completed)
"""

from datetime import date, datetime, time, timedelta

from sqlalchemy.orm import Session

from app.models.driver_monitoring import DriverDayCheck, DriverHold
from app.models.holiday import Holiday
from app.models.leave_request import LeaveRequest
from app.models.trip_helper import TripHelper
from app.models.trips import Trip, TripStatus
from app.services.driver_availability import NON_WORKING_HOLIDAYS, crew, expected_on
from app.services.trip_payroll_service import now_ph, to_ph, to_utc

DONE = (
    TripStatus.PENDING_MANUAL_APPROVAL,
    TripStatus.PENDING_APPROVAL,
    TripStatus.PENDING_OFFICE_REVIEW,
    TripStatus.PENDING_FINANCE_REVIEW,
    TripStatus.COMPLETED,
)


def _days(start: date, end: date):
    d = start
    while d <= end:
        yield d
        d += timedelta(days=1)


def report(db: Session, start: date, end: date, kind: str | None = None) -> dict:
    today = now_ph().date()
    last = min(end, today)
    people = crew(db)
    if kind in ("Driver", "Helper"):
        people = [p for p in people if p["kind"] == kind]
    emp_ids = [p["employee"].id for p in people]
    user_to_emp = {p["user_id"]: p["employee"].id for p in people if p["user_id"] and p["kind"] == "Driver"}
    # A helper who also drives (relief driver) has a login too.
    for p in people:
        if p["user_id"] and p["user_id"] not in user_to_emp:
            user_to_emp[p["user_id"]] = p["employee"].id

    # --- Trips in the period (by start time, PH date).
    utc_start = to_utc(datetime.combine(start, time.min))
    utc_end = to_utc(datetime.combine(end + timedelta(days=1), time.min))
    started = (
        Trip.start_time >= utc_start,
        Trip.start_time < utc_end,
        Trip.status.notin_((TripStatus.ASSIGNED, TripStatus.CANCELLED)),
    )
    trip_days: dict[int, set] = {i: set() for i in emp_ids}
    trips_done: dict[int, set] = {i: set() for i in emp_ids}

    def add(emp_id, trip):
        trip_days[emp_id].add(to_ph(trip.start_time).date())
        if trip.status in DONE:
            trips_done[emp_id].add(trip.id)

    for trip in db.query(Trip).filter(Trip.driver_id.in_(list(user_to_emp) or [0]), *started):
        add(user_to_emp[trip.driver_id], trip)
    for helper_id, trip in (
        db.query(TripHelper.helper_id, Trip)
        .join(Trip, Trip.id == TripHelper.trip_id)
        .filter(TripHelper.helper_id.in_(emp_ids or [0]), *started)
    ):
        add(helper_id, trip)

    # --- Holidays, leave, holds and Operations' day checks in the period.
    holidays = {
        h.holiday_date
        for h in db.query(Holiday).filter(
            Holiday.is_active.is_(True),
            Holiday.scope == "national",
            Holiday.holiday_type.in_(NON_WORKING_HOLIDAYS),
            Holiday.holiday_date >= start,
            Holiday.holiday_date <= end,
        )
    }
    leave: dict[int, set] = {}
    for lv in db.query(LeaveRequest).filter(
        LeaveRequest.employee_id.in_(emp_ids or [0]),
        LeaveRequest.status == "approved",
        LeaveRequest.start_date <= end,
        LeaveRequest.end_date >= start,
    ):
        leave.setdefault(lv.employee_id, set()).update(
            _days(max(lv.start_date, start), min(lv.end_date, end))
        )
    hold: dict[int, set] = {}
    for h in db.query(DriverHold).filter(
        DriverHold.employee_id.in_(emp_ids or [0]),
        DriverHold.started_at < utc_end,
        (DriverHold.released_at.is_(None)) | (DriverHold.released_at >= utc_start),
    ):
        h_from = max(to_ph(h.started_at).date(), start)
        h_to = min(to_ph(h.released_at).date() if h.released_at else end, end)
        hold.setdefault(h.employee_id, set()).update(_days(h_from, h_to))
    checks: dict[tuple, str] = {}
    for c in db.query(DriverDayCheck).filter(
        DriverDayCheck.employee_id.in_(emp_ids or [0]),
        DriverDayCheck.day >= start,
        DriverDayCheck.day <= end,
        DriverDayCheck.status != "returned",
    ):
        checks[(c.employee_id, c.day)] = c.action

    rows = []
    for p in people:
        emp = p["employee"]
        eid = emp.id
        hired = emp.date_hired or start
        counts = {"eligible": 0, "trip_days": 0, "standby": 0, "absent": 0, "unaccounted": 0,
                  "leave": 0, "hold": 0, "rest": 0, "extra_trip_days": 0}
        for day in _days(max(start, hired), last):
            had_trip = day in trip_days[eid]
            if day in leave.get(eid, ()):
                reason = "leave"
            elif day in hold.get(eid, ()):
                reason = "hold"
            elif day in holidays or not expected_on(emp, day):
                reason = "rest"
            else:
                reason = None
            if reason and not had_trip:
                counts[reason] += 1
                continue
            counts["eligible"] += 1
            if had_trip:
                counts["trip_days"] += 1
                if reason:
                    counts["extra_trip_days"] += 1
                continue
            action = checks.get((eid, day))
            if action == "no_load":
                counts["standby"] += 1
            elif action == "absent":
                counts["absent"] += 1
            else:
                counts["unaccounted"] += 1
        trips = len(trips_done[eid])
        eligible = counts["eligible"]
        rows.append({
            "employee_id": eid,
            "name": f"{emp.first_name or ''} {emp.last_name or ''}".strip(),
            "kind": p["kind"],
            "department": emp.department,
            "schedule": emp.schedule_template.name if emp.schedule_template else None,
            "trips": trips,
            **counts,
            "utilization": round(counts["trip_days"] / eligible * 100, 1) if eligible else None,
            "productivity": round(trips / eligible, 2) if eligible else None,
        })
    rows.sort(key=lambda r: (r["utilization"] is None, -(r["utilization"] or 0), r["name"]))

    with_days = [r for r in rows if r["eligible"]]
    total_eligible = sum(r["eligible"] for r in with_days)
    summary = {
        "people": len(rows),
        "drivers": sum(1 for r in rows if r["kind"] == "Driver"),
        "helpers": sum(1 for r in rows if r["kind"] == "Helper"),
        "eligible": total_eligible,
        "trip_days": sum(r["trip_days"] for r in with_days),
        "trips": sum(r["trips"] for r in rows),
        "standby": sum(r["standby"] for r in rows),
        "absent": sum(r["absent"] for r in rows),
        "unaccounted": sum(r["unaccounted"] for r in rows),
        # Average of each person's %, as in the ticket ("average utilization").
        "average_utilization": round(sum(r["utilization"] for r in with_days) / len(with_days), 1)
        if with_days else None,
        "overall_productivity": round(sum(r["trips"] for r in with_days) / total_eligible, 2)
        if total_eligible else None,
    }
    return {
        "date_from": start.isoformat(),
        "date_to": end.isoformat(),
        "counted_to": last.isoformat() if last >= start else None,
        "rows": rows,
        "summary": summary,
    }
