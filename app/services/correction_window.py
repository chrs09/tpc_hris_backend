"""Trip correction cutoff: a finished trip -- even one Finance already
cleared -- can be corrected until the EARLIER of
  * its payment date: the pay date of the driver's pay run covering the
    trip's date (or, before that run exists, the payday from the payroll
    group's cutoff rule), and
  * its closing date: the last day of the trip's month + N days, the day
    Finance closes that month's books (setting "trip_correction_close_days",
    default 5).

E.g. trip Dec 1, paid Dec 31, December closes Jan 5 -> correctable until
Dec 31. Trip Dec 28, paid Jan 15, December closes Jan 5 -> until Jan 5;
filed Jan 10 = not allowed. Dates are Manila time; the last day counts.
"""

from calendar import monthrange
from datetime import date, datetime, timedelta

from fastapi import HTTPException
from sqlalchemy.orm import Session

from app.models.app_setting import AppSetting
from app.models.payroll_run import PayrollRun

CLOSE_DAYS_KEY = "trip_correction_close_days"
DEFAULT_CLOSE_DAYS = 5
_PH = timedelta(hours=8)


def _fmt(d: date) -> str:
    return d.strftime("%b %d, %Y").replace(" 0", " ")


def today_ph() -> date:
    return (datetime.utcnow() + _PH).date()


def close_days(db: Session) -> int:
    row = db.query(AppSetting).filter(AppSetting.key == CLOSE_DAYS_KEY).first()
    try:
        return max(int(row.value), 0) if row else DEFAULT_CLOSE_DAYS
    except (TypeError, ValueError):
        return DEFAULT_CLOSE_DAYS


def set_close_days(db: Session, days: int) -> int:
    days = max(int(days), 0)
    row = db.query(AppSetting).filter(AppSetting.key == CLOSE_DAYS_KEY).first()
    if row is None:
        row = AppSetting(
            key=CLOSE_DAYS_KEY,
            value=str(days),
            description="Trip corrections: a month closes this many days after month end.",
        )
        db.add(row)
    else:
        row.value = str(days)
    db.commit()
    return days


def closing_date(db: Session, day: date) -> date:
    last = date(day.year, day.month, monthrange(day.year, day.month)[1])
    return last + timedelta(days=close_days(db))


def payment_date(db: Session, trip) -> date | None:
    """Pay date of the driver's pay run covering the trip's date; before
    the run exists, the payday from the payroll group's cutoff rule."""
    from app.services.filing_deadline import rule_on, trip_day, trip_employee
    from app.services.job_history import state_on
    from app.services.payroll_cutoffs import cutoff_containing, payout_date
    from app.services.payroll_groups import payroll_key

    day = trip_day(trip)
    employee = trip_employee(db, trip)
    if day is None or employee is None:
        return None
    state = state_on(db, employee, day) or {}
    department = state.get("department") or employee.department
    names = [
        n
        for n in (
            payroll_key(db, department, state.get("payroll_type") or employee.payroll_type),
            department,
        )
        if n
    ]
    if names:
        run = (
            db.query(PayrollRun)
            .filter(
                PayrollRun.department.in_(names),
                PayrollRun.period_start <= day,
                PayrollRun.period_end >= day,
                PayrollRun.pay_date.isnot(None),
            )
            .order_by(PayrollRun.id.desc())
            .first()
        )
        if run:
            return run.pay_date
    rule = rule_on(db, employee, day)
    if rule is None:
        return None
    start, end = cutoff_containing(rule, day)
    return payout_date(rule, start, end)


def window(db: Session, trip) -> dict | None:
    """{trip_date, payment_date, closing_date, until, open, basis} or None
    when the trip has no date."""
    from app.services.filing_deadline import trip_day

    day = trip_day(trip)
    if day is None:
        return None
    closing = closing_date(db, day)
    paid = payment_date(db, trip)
    until = min(closing, paid) if paid else closing
    return {
        "trip_date": day.isoformat(),
        "payment_date": paid.isoformat() if paid else None,
        "closing_date": closing.isoformat(),
        "until": until.isoformat(),
        "basis": "payment" if paid and paid <= closing else "closing",
        "open": today_ph() <= until,
    }


def ensure_window_open(db: Session, trip, stage: str = "file") -> None:
    """409 once the trip's correction window has passed."""
    w = window(db, trip)
    if not w or w["open"]:
        return
    until = date.fromisoformat(w["until"])
    if w["basis"] == "payment":
        why = f"its payroll was paid on {_fmt(until)}"
    else:
        month = date.fromisoformat(w["trip_date"]).strftime("%B %Y")
        why = f"{month} was closed on {_fmt(until)}"
    what = "approved" if stage == "approve" else "corrected"
    raise HTTPException(
        status_code=409,
        detail=f"This trip can no longer be {what}: {why}.",
    )
