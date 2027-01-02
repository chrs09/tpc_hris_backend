"""Trip correction cutoff: a finished trip -- even one Finance already
cleared -- can be corrected until the EARLIER of
  * its payment date: the pay date of the driver's pay run covering the
    trip's date (or, before that run exists, the payday from the payroll
    group's cutoff rule), and
  * the day Finance closes the trip's month (Finance -> Closing Period,
    app/services/closing_period.py). Reopening the month allows it again.

E.g. trip Dec 1, paid Dec 31 -> correctable until Dec 31. Trip Dec 28, paid
Jan 15, December closed on Jan 5 -> not allowed on Jan 10. Dates are Manila
time; the payment date itself still counts.
"""

from datetime import date, datetime, timedelta

from fastapi import HTTPException
from sqlalchemy.orm import Session

from app.models.payroll_run import PayrollRun

_PH = timedelta(hours=8)


def _fmt(d: date) -> str:
    return f"{d:%b} {d.day}, {d.year}"


def today_ph() -> date:
    return (datetime.utcnow() + _PH).date()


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
    """{trip_date, payment_date, closed, until, open, basis} or None when
    the trip has no date. until None = no payment date known yet."""
    from app.services.closing_period import is_closed
    from app.services.filing_deadline import trip_day

    day = trip_day(trip)
    if day is None:
        return None
    closed = is_closed(db, day)
    paid = payment_date(db, trip)
    return {
        "trip_date": day.isoformat(),
        "payment_date": paid.isoformat() if paid else None,
        "closed": closed,
        "until": paid.isoformat() if paid else None,
        "basis": "closing" if closed else "payment",
        "open": not closed and (paid is None or today_ph() <= paid),
    }


def ensure_window_open(db: Session, trip, stage: str = "file") -> None:
    """409 once the trip's correction window has passed."""
    w = window(db, trip)
    if not w or w["open"]:
        return
    if w["closed"]:
        month = date.fromisoformat(w["trip_date"]).strftime("%B %Y")
        why = f"{month} is closed. Ask Finance to reopen the month first"
    else:
        why = f"its payroll was paid on {_fmt(date.fromisoformat(w['until']))}"
    what = "approved" if stage == "approve" else "corrected"
    raise HTTPException(
        status_code=409,
        detail=f"This trip can no longer be {what}: {why}.",
    )
