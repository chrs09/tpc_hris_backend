# app/api/payroll/payroll_cutoffs.py
#
# Payroll Cutoffs: how each department (employee group) is paid --
# semi-monthly, weekly or monthly -- read by the Payroll page to build
# its cutoff periods. See app/models/payroll_cutoff_rule.py for what each
# field means.

from datetime import date, datetime, timedelta

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy.orm import Session

from app.core.database import get_db
from app.core.dependencies import get_current_user, require_role_or_module
from app.models.employees import Employee
from app.models.payroll_cutoff_rule import PayrollCutoffRule
from app.models.user import User

router = APIRouter(prefix="/payroll-cutoffs", tags=["Payroll Cutoffs"])

# Reading: the Payroll page builds its cutoffs from these, so Payroll or
# Payroll Cutoffs. Changing: Payroll Cutoffs only ("Can edit: No" makes it
# view-only).
_require_payroll = require_role_or_module(
    roles=["admin", "payroll_admin"],
    module_key=["payroll.payroll", "payroll.payroll_cutoffs"],
)
_require_cutoffs = require_role_or_module(
    roles=["admin", "payroll_admin"], module_key="payroll.payroll_cutoffs"
)

SCHEDULE_TYPES = ("semi_monthly", "weekly", "monthly")


class CutoffRuleIn(BaseModel):
    schedule_type: str
    first_start_day: int | None = None
    second_start_day: int | None = None
    first_payout_day: int | None = None
    second_payout_day: int | None = None
    week_start_day: int | None = None
    payout_offset_days: int | None = None
    # Filing deadline (superadmin only; see app/services/filing_deadline.py).
    filing_close_days: int | None = None
    approval_extra_days: int | None = None


def _serialize(rule: PayrollCutoffRule) -> dict:
    return {
        "department": rule.department,
        "schedule_type": rule.schedule_type,
        "first_start_day": rule.first_start_day,
        "second_start_day": rule.second_start_day,
        "first_payout_day": rule.first_payout_day,
        "second_payout_day": rule.second_payout_day,
        "week_start_day": rule.week_start_day,
        "payout_offset_days": rule.payout_offset_days,
        "filing_close_days": rule.filing_close_days,
        "approval_extra_days": rule.approval_extra_days,
        "updated_at": rule.updated_at,
    }


def _payout_day(value, label):
    if value is None or not (0 <= value <= 31):
        raise HTTPException(
            status_code=400, detail=f"{label} must be 1-31, or 0 for month end."
        )
    return value


@router.get("/trip-periods")
def trip_periods(
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Pay periods for the trip filters (Trip Approvals, a driver's
    Trips), with paydays -- the same cutoffs the Payroll page uses.

    mine:   the logged-in person's own group (drivers / helpers), or None
    groups: every group with a cutoff rule, for the admin page
    Only cutoff days and paydays -- nothing sensitive, so any login."""
    from app.services.payroll_cutoffs import employee_rule, recent_periods
    from app.services.trip_payroll_service import now_ph

    today = now_ph().date()
    mine = None
    employee = db.get(Employee, current_user.employee_id) if current_user.employee_id else None
    if employee is not None:
        rule = employee_rule(db, employee)
        from app.services.filing_deadline import deadlines, serialize

        mine = {
            "group": rule.department if rule else (employee.department or None),
            "periods": recent_periods(rule, today),
            # This cutoff's filing deadline (None = no deadline set).
            "filing": serialize(deadlines(rule, today)),
        }
    rules = db.query(PayrollCutoffRule).order_by(PayrollCutoffRule.department).all()
    return {
        "mine": mine,
        "groups": [
            {"group": r.department, "periods": recent_periods(r, today)} for r in rules
        ],
    }


@router.get("/filing-status")
def filing_status(
    group: str,
    date_from: date,
    date_to: date,
    db: Session = Depends(get_db),
    current_user: User = Depends(_require_payroll),
):
    """What isn't cleared yet for a payroll group's cutoff: pending time
    corrections, pending trip corrections, trips not yet finance-approved
    and trip expenses not yet settled -- with the group's filing deadline.
    Shown on the Payroll page before running the payroll."""
    from app.models.payroll_group import PayrollGroup
    from app.models.time_correction import TimeCorrectionRequest
    from app.models.trip_correction import TripCorrection
    from app.models.trip_expense import TripExpense
    from app.models.trips import Trip, TripStatus
    from app.services.filing_deadline import deadlines, serialize
    from app.services.payroll_groups import departments_of, normalize_payroll_type

    if date_to < date_from:
        raise HTTPException(status_code=400, detail="date_to is before date_from.")
    rule = db.query(PayrollCutoffRule).filter(PayrollCutoffRule.department == group).first()
    pg = db.query(PayrollGroup).filter(PayrollGroup.name == group).first()
    departments = [d.lower() for d in departments_of(pg)] if pg else [group.lower()]

    employees = [
        e
        for e in db.query(Employee).filter(Employee.department.isnot(None)).all()
        if e.department.lower() in departments
        and (not pg or not pg.payroll_type or normalize_payroll_type(e.payroll_type) == pg.payroll_type)
    ]
    names = {e.id: f"{e.first_name} {e.last_name}" for e in employees}
    users = (
        db.query(User.id, User.employee_id).filter(User.employee_id.in_(list(names) or [0])).all()
        if names
        else []
    )
    user_emp = {u.id: u.employee_id for u in users}

    LIMIT = 100
    time_rows = (
        db.query(TimeCorrectionRequest)
        .filter(
            TimeCorrectionRequest.employee_id.in_(list(names) or [0]),
            TimeCorrectionRequest.status == "pending",
            TimeCorrectionRequest.attendance_date >= date_from,
            TimeCorrectionRequest.attendance_date <= date_to,
        )
        .order_by(TimeCorrectionRequest.attendance_date)
        .all()
    )

    utc_from = datetime.combine(date_from, datetime.min.time()) - timedelta(hours=8)
    utc_to = datetime.combine(date_to + timedelta(days=1), datetime.min.time()) - timedelta(hours=8)
    trips = (
        db.query(Trip)
        .filter(
            Trip.driver_id.in_(list(user_emp) or [0]),
            Trip.start_time >= utc_from,
            Trip.start_time < utc_to,
            Trip.is_archived.is_(False),
        )
        .all()
        if user_emp
        else []
    )
    trip_ids = [t.id for t in trips]
    by_id = {t.id: t for t in trips}

    def trip_label(t):
        day = (t.start_time + timedelta(hours=8)).date().isoformat() if t.start_time else ""
        return {
            "trip_id": t.id,
            "ticket_no": t.ticket_no,
            "date": day,
            "driver": names.get(user_emp.get(t.driver_id)),
        }

    def status_of(t):
        return t.status.value if hasattr(t.status, "value") else str(t.status)

    open_trips = [
        {**trip_label(t), "status": status_of(t)}
        for t in sorted(trips, key=lambda t: t.start_time)
        if status_of(t) not in (TripStatus.COMPLETED.value, TripStatus.CANCELLED.value)
    ]
    trip_corrections = (
        db.query(TripCorrection)
        .filter(TripCorrection.trip_id.in_(trip_ids or [0]), TripCorrection.status == "pending")
        .all()
        if trip_ids
        else []
    )
    expenses = (
        db.query(TripExpense)
        .filter(
            TripExpense.trip_id.in_(trip_ids or [0]),
            TripExpense.status.notin_(("completed", "rejected", "cancelled")),
        )
        .all()
        if trip_ids
        else []
    )

    return {
        "group": group,
        "date_from": date_from.isoformat(),
        "date_to": date_to.isoformat(),
        "filing": serialize(deadlines(rule, date_from)),
        "time_corrections": [
            {
                "id": c.id,
                "employee": names.get(c.employee_id),
                "date": c.attendance_date.isoformat(),
            }
            for c in time_rows[:LIMIT]
        ],
        "time_corrections_count": len(time_rows),
        "trip_corrections": [
            {"id": c.id, **trip_label(by_id[c.trip_id])} for c in trip_corrections[:LIMIT]
        ],
        "trip_corrections_count": len(trip_corrections),
        "trips": open_trips[:LIMIT],
        "trips_count": len(open_trips),
        "trip_expenses": [
            {"id": x.id, "kind": x.kind, "status": x.status, **trip_label(by_id[x.trip_id])}
            for x in expenses[:LIMIT]
        ],
        "trip_expenses_count": len(expenses),
    }


@router.get("")
def list_cutoff_rules(
    db: Session = Depends(get_db),
    current_user: User = Depends(_require_payroll),
):
    """Every rule, plus the departments employees are in -- so the page
    can show groups that still have no cutoff set."""
    rules = db.query(PayrollCutoffRule).order_by(PayrollCutoffRule.department).all()
    departments = sorted(
        {
            row[0]
            for row in db.query(Employee.department)
            .filter(Employee.is_active == 1, Employee.department.isnot(None))
            .all()
            if row[0]
        }
    )
    return {"rules": [_serialize(r) for r in rules], "departments": departments}


@router.put("/{department}")
def save_cutoff_rule(
    department: str,
    payload: CutoffRuleIn,
    db: Session = Depends(get_db),
    current_user: User = Depends(_require_cutoffs),
):
    department = department.strip()
    if not department or len(department) > 50:
        raise HTTPException(status_code=400, detail="Invalid department.")
    if payload.schedule_type not in SCHEDULE_TYPES:
        raise HTTPException(status_code=400, detail="Invalid schedule type.")

    values = {
        "first_start_day": None,
        "second_start_day": None,
        "first_payout_day": None,
        "second_payout_day": None,
        "week_start_day": None,
        "payout_offset_days": None,
    }
    if payload.schedule_type == "semi_monthly":
        s1, s2 = payload.first_start_day, payload.second_start_day
        if s1 is None or s2 is None or not (1 <= s1 < s2 <= 28):
            raise HTTPException(
                status_code=400,
                detail="Cutoff start days must be between 1 and 28, first before second.",
            )
        values.update(
            first_start_day=s1,
            second_start_day=s2,
            first_payout_day=_payout_day(payload.first_payout_day, "First payout day"),
            second_payout_day=_payout_day(payload.second_payout_day, "Second payout day"),
        )
    elif payload.schedule_type == "weekly":
        ws, off = payload.week_start_day, payload.payout_offset_days
        if ws is None or not (0 <= ws <= 6):
            raise HTTPException(status_code=400, detail="Pick the day the week starts.")
        if off is None or not (0 <= off <= 14):
            raise HTTPException(
                status_code=400, detail="Payout must be 0-14 days after the cutoff."
            )
        values.update(week_start_day=ws, payout_offset_days=off)
    else:
        values.update(
            first_payout_day=_payout_day(payload.first_payout_day, "Payout day")
        )

    rule = (
        db.query(PayrollCutoffRule)
        .filter(PayrollCutoffRule.department == department)
        .first()
    )
    if not rule:
        rule = PayrollCutoffRule(department=department)
        db.add(rule)
    rule.schedule_type = payload.schedule_type
    for key, value in values.items():
        setattr(rule, key, value)

    # Filing deadline: only a superadmin sets it; others keep what's there.
    role = current_user.role.value if hasattr(current_user.role, "value") else str(current_user.role)
    if role == "superadmin":
        close, extra = payload.filing_close_days, payload.approval_extra_days
        if close is not None and not (-31 <= close <= 31):
            raise HTTPException(
                status_code=400,
                detail="Filing closes between 31 days before and 31 days after the cutoff ends.",
            )
        if extra is not None and not (0 <= extra <= 31):
            raise HTTPException(status_code=400, detail="Approvers' extra days must be 0-31.")
        rule.filing_close_days = close
        rule.approval_extra_days = None if close is None else (extra or 0)
    rule.updated_by_user_id = current_user.id
    rule.updated_at = datetime.utcnow()
    db.commit()
    db.refresh(rule)
    return _serialize(rule)


@router.delete("/{department}")
def delete_cutoff_rule(
    department: str,
    db: Session = Depends(get_db),
    current_user: User = Depends(_require_cutoffs),
):
    rule = (
        db.query(PayrollCutoffRule)
        .filter(PayrollCutoffRule.department == department)
        .first()
    )
    if not rule:
        raise HTTPException(status_code=404, detail="No cutoff set for that department.")
    db.delete(rule)
    db.commit()
    return {"message": "Cutoff removed."}
