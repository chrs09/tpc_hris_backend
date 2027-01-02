"""Closing period (Finance -> Closing Period), one for the whole company.

Finance (Org Chart tick "Closing Period", Can edit: Yes) or a superadmin
closes a month after it ends. From then on nobody -- superadmin included --
can add, edit or delete a finance / trip transaction dated on or before
the closing date. To fix one: reopen the month with a reason, fix it, close
again. Every close and reopen is kept in tpc_closing_logs.

Call ensure_open() with the transaction's own date. Steps dated today on an
older record (e.g. paying a December bill in January) are dated in the open
month, so check the payment's date, not the bill's.

Not covered: attendance, overtime, leave, schedules (locked by their
payroll instead, app/services/payroll_lock.py).
"""

import json
from calendar import monthrange
from datetime import date, datetime, timedelta

from fastapi import HTTPException
from sqlalchemy import func, or_
from sqlalchemy.orm import Session

from app.models.closing_log import ClosingLog

KEY = "finance.closing_period"
_PH = timedelta(hours=8)


def fmt(d: date) -> str:
    return f"{d:%b} {d.day}, {d.year}"


def today_ph() -> date:
    return (datetime.utcnow() + _PH).date()


def ph_day(value) -> date | None:
    """A date as is; a stored (UTC) datetime as its Manila date."""
    if isinstance(value, datetime):
        return (value + _PH).date()
    return value


def month_end(d: date) -> date:
    return date(d.year, d.month, monthrange(d.year, d.month)[1])


def parse_month(value: str) -> date:
    """"2026-12" -> Dec 1, 2026."""
    try:
        return datetime.strptime((value or "").strip(), "%Y-%m").date()
    except ValueError:
        raise HTTPException(status_code=400, detail="Pick a month.")


def latest(db: Session) -> ClosingLog | None:
    return db.query(ClosingLog).order_by(ClosingLog.id.desc()).first()


def closed_through(db: Session) -> date | None:
    """The closing date: everything dated on or before it is locked."""
    row = latest(db)
    return row.closed_through if row else None


def is_closed(db: Session, day) -> bool:
    day = ph_day(day)
    end = closed_through(db) if day else None
    return bool(end and day <= end)


def ensure_open(db: Session, day, what: str = "this") -> None:
    """409 when `day` (date, or stored UTC datetime) is in a closed month."""
    day = ph_day(day)
    if day and is_closed(db, day):
        raise HTTPException(
            status_code=409,
            detail=(
                f"{day:%B %Y} is closed, so {what} dated {fmt(day)} can't be added or changed. "
                "Ask Finance to reopen the month first."
            ),
        )


def ensure_trip_open(db: Session, trip, what: str = "this trip") -> None:
    if trip is not None:
        ensure_open(db, trip.start_time or trip.created_at, what)


def can_close(db: Session, user) -> bool:
    from app.core.dependencies import has_editable_grant

    return has_editable_grant(db, user, [KEY])


def due_month_end(db: Session) -> date | None:
    """Last month's end when it isn't closed yet (the reminder)."""
    last = today_ph().replace(day=1) - timedelta(days=1)
    end = closed_through(db)
    return None if end and end >= last else last


def checklist(db: Session, end: date) -> list[dict]:
    """What's still unfinished dated up to `end` (and after the last closed
    month). Warnings only -- they don't stop the closing."""
    from app.models.finance_expense import FinanceExpense
    from app.models.fuel_request import FuelRequest
    from app.models.inventory import InvDoc, InvReceiving
    from app.models.payroll_run import PayrollRun
    from app.models.trip_charge import TripCharge
    from app.models.trip_correction import TripCorrection
    from app.models.trip_expense import TripExpense
    from app.models.trips import Trip, TripStatus
    from app.services import expense_steps as steps
    from app.services.payroll_lock import LOCKED_STATUSES

    after = closed_through(db)
    hi = datetime.combine(end + timedelta(days=1), datetime.min.time()) - _PH
    lo = datetime.combine(after + timedelta(days=1), datetime.min.time()) - _PH if after else None

    def count(model, *conditions):
        return db.query(func.count(model.id)).filter(*conditions)

    def moment(column):
        return [column < hi] + ([column >= lo] if lo else [])

    def dated(column):
        return [column <= end] + ([column > after] if after else [])

    trip_at = func.coalesce(Trip.start_time, Trip.created_at)
    expense_day = func.coalesce(FinanceExpense.date, func.date(FinanceExpense.created_at))
    rows = [
        (
            "trips", "Trips not cleared by Finance yet", "/dashboard/finance/trips",
            count(Trip, Trip.status.notin_((TripStatus.COMPLETED, TripStatus.CANCELLED)),
                  Trip.is_archived.is_(False), *moment(trip_at)),
        ),
        (
            "corrections", "Trip corrections waiting for approval", "/dashboard/admin/trip-corrections",
            count(TripCorrection, TripCorrection.status == "pending", *moment(trip_at))
            .join(Trip, Trip.id == TripCorrection.trip_id),
        ),
        (
            "expenses_receive", "Expenses not received yet (or returned)", "/dashboard/finance/expenses",
            count(FinanceExpense, FinanceExpense.step.in_((steps.FOR_RECEIVING, steps.RETURNED)),
                  *dated(expense_day)),
        ),
        (
            "expenses_pay", "Expenses not paid yet (can still be paid after closing)",
            "/dashboard/finance/expenses",
            count(FinanceExpense, FinanceExpense.step == steps.FOR_PAYMENT, *dated(expense_day)),
        ),
        (
            "trip_expenses", "Trip budgets / expense reports not settled",
            "/dashboard/approvals?tab=trip_expense",
            count(TripExpense, TripExpense.status.notin_(("completed", "rejected", "cancelled")),
                  *moment(func.coalesce(trip_at, TripExpense.created_at)))
            .outerjoin(Trip, Trip.id == TripExpense.trip_id),
        ),
        (
            "charges", "Trip charges not approved yet", "/dashboard/admin/trip-charges",
            count(TripCharge, TripCharge.status.notin_(("approved", "cancelled")),
                  *dated(TripCharge.incident_date)),
        ),
        (
            "fuel", "Fuel requests not completed", "/dashboard/admin/fuel-requests",
            count(FuelRequest, FuelRequest.status.in_(("issued", "returned", "receipt_submitted")),
                  *moment(FuelRequest.created_at)),
        ),
        (
            "receivings", "Inventory receivings still in draft", "/dashboard/inventory/receiving",
            count(InvReceiving, InvReceiving.status == "draft",
                  *dated(func.coalesce(InvReceiving.doc_date, func.date(InvReceiving.created_at)))),
        ),
        (
            "adjustments", "Inventory count adjustments waiting for approval", "/dashboard/inventory/moves",
            count(InvDoc, InvDoc.status == "pending",
                  *dated(func.coalesce(InvDoc.doc_date, func.date(InvDoc.created_at)))),
        ),
        (
            "pay_runs", "Pay runs not locked yet (payroll has its own lock)", "/dashboard/payroll",
            count(PayrollRun, or_(PayrollRun.status.is_(None), PayrollRun.status.notin_(LOCKED_STATUSES)),
                  *dated(PayrollRun.period_end)),
        ),
    ]
    return [
        {"key": key, "label": label, "path": path, "count": int(query.scalar() or 0)}
        for key, label, path, query in rows
    ]


def close(db: Session, first: date, user, note: str | None) -> ClosingLog:
    end = month_end(first)
    before = closed_through(db)
    if end >= today_ph():
        raise HTTPException(
            status_code=400, detail=f"{end:%B %Y} isn't over yet. It can be closed from {fmt(end + timedelta(days=1))}."
        )
    if before and end <= before:
        raise HTTPException(status_code=400, detail=f"{end:%B %Y} is already closed.")
    items = [{k: i[k] for k in ("key", "label", "count")} for i in checklist(db, end) if i["count"]]
    row = ClosingLog(
        action="close", closed_before=before, closed_through=end,
        note=(note or "").strip()[:2000] or None,
        open_items=json.dumps(items) if items else None, user_id=user.id,
    )
    db.add(row)
    db.commit()
    return row


def reopen(db: Session, first: date, user, reason: str) -> ClosingLog:
    """Reopens `first`'s month and every month after it: the closing date
    goes back to the end of the month before."""
    reason = (reason or "").strip()
    if not reason:
        raise HTTPException(status_code=400, detail="Give the reason for reopening.")
    before = closed_through(db)
    if before is None or first > before:
        raise HTTPException(status_code=400, detail=f"{first:%B %Y} isn't closed.")
    row = ClosingLog(
        action="reopen", closed_before=before, closed_through=first - timedelta(days=1),
        note=reason[:2000], user_id=user.id,
    )
    db.add(row)
    db.commit()
    return row
