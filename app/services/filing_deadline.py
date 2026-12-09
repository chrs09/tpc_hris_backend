"""Filing deadline per payroll group (Payroll Groups -> Cutoff).

For a cutoff start..end of the employee's group:
  file_by    = end + filing_close_days      (negative = before the end)
  approve_by = file_by + approval_extra_days
Time corrections, trip corrections, trip expenses are FILED by file_by;
approvals (correction chain, trip office / finance review, trip expense
review) are done by approve_by. Both end at 11:59 PM Manila time.
No filing_close_days on the rule = no deadline. Superadmin is never
blocked.

Trips follow the driver's group and the trip's date (start time, PH).
"""

from datetime import date, datetime, timedelta

from fastapi import HTTPException
from sqlalchemy.orm import Session

from app.models.employees import Employee
from app.models.payroll_cutoff_rule import PayrollCutoffRule
from app.services.payroll_cutoffs import cutoff_containing

_PH = timedelta(hours=8)


def _today_ph() -> date:
    return (datetime.utcnow() + _PH).date()


def _is_superadmin(user) -> bool:
    if user is None:
        return False
    role = user.role.value if hasattr(user.role, "value") else str(user.role)
    return role == "superadmin"


def _fmt(d: date) -> str:
    return d.strftime("%b %d, %Y").replace(" 0", " ")


def rule_on(db: Session, employee: Employee | None, day: date) -> PayrollCutoffRule | None:
    """The cutoff rule of the group the employee was in on `day`."""
    if employee is None:
        return None
    from app.services.job_history import state_on
    from app.services.payroll_groups import payroll_key

    state = state_on(db, employee, day) or {}
    department = state.get("department") or employee.department
    if not department:
        return None
    names = [payroll_key(db, department, state.get("payroll_type") or employee.payroll_type), department]
    for name in names:
        rule = db.query(PayrollCutoffRule).filter(PayrollCutoffRule.department == name).first()
        if rule:
            return rule
    return None


def deadlines(rule: PayrollCutoffRule | None, day: date) -> dict | None:
    """{start, end, file_by, approve_by} for the cutoff holding `day`, or
    None when the group has no filing deadline."""
    if rule is None or rule.filing_close_days is None:
        return None
    start, end = cutoff_containing(rule, day)
    file_by = end + timedelta(days=rule.filing_close_days)
    approve_by = file_by + timedelta(days=max(rule.approval_extra_days or 0, 0))
    return {"start": start, "end": end, "file_by": file_by, "approve_by": approve_by}


def serialize(d: dict | None) -> dict | None:
    if not d:
        return None
    today = _today_ph()
    return {
        "cutoff_from": d["start"].isoformat(),
        "cutoff_to": d["end"].isoformat(),
        "file_by": d["file_by"].isoformat(),
        "approve_by": d["approve_by"].isoformat(),
        "filing_open": today <= d["file_by"],
        "approval_open": today <= d["approve_by"],
    }


def employee_deadlines(db: Session, employee: Employee | None, day: date) -> dict | None:
    return deadlines(rule_on(db, employee, day), day)


def ensure_open(db: Session, employee: Employee | None, day, user, stage: str = "file") -> None:
    """409 when filing ("file") or approving ("approve") for `day` is past
    the employee's group deadline. Superadmin is never blocked."""
    if day is None or _is_superadmin(user):
        return
    if isinstance(day, datetime):
        day = day.date()
    d = employee_deadlines(db, employee, day)
    if not d:
        return
    limit = d["approve_by"] if stage == "approve" else d["file_by"]
    if _today_ph() <= limit:
        return
    period = f"{_fmt(d['start'])} - {_fmt(d['end'])}"
    what = "Approval" if stage == "approve" else "Filing"
    raise HTTPException(
        status_code=409,
        detail=f"{what} for the {period} cutoff closed on {_fmt(limit)}. Ask a superadmin.",
    )


def trip_day(trip) -> date | None:
    when = getattr(trip, "start_time", None) or getattr(trip, "created_at", None)
    return (when + _PH).date() if when else None


def trip_employee(db: Session, trip) -> Employee | None:
    from app.models.user import User

    driver = db.get(User, trip.driver_id) if getattr(trip, "driver_id", None) else None
    if driver is None or not driver.employee_id:
        return None
    return db.get(Employee, driver.employee_id)


def ensure_trip_open(db: Session, trip, user, stage: str = "file") -> None:
    """Same check for a trip: the driver's group, the trip's date."""
    if trip is None or _is_superadmin(user):
        return
    ensure_open(db, trip_employee(db, trip), trip_day(trip), user, stage)
