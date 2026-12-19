"""Internal work history (201 -> Work History): department, position, pay
type and rates from an effective date (app/models/employee_job_change.py).

- record_change(): a change effective today or earlier updates the
  employee now; a future one is SCHEDULED and applied on its date by
  apply_due_changes() (run at startup and whenever the 201 / payroll
  loads).
- submit_change() / approve_change() / reject_change(): a change entered by
  someone who isn't the HR approver waits as PENDING
  (app/services/hr_approvals.py); approving runs the same checks again
  and then records it like record_change().
- state_on(): what was true for an employee on a given day.
- segments(): an employee's spans within a cutoff, one per department /
  pay setting -- payroll pays each span in its own department.
"""

from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

from fastapi import HTTPException
from sqlalchemy.orm import Session

from app.models.employee_job_change import EmployeeJobChange
from app.models.employees import Employee

FIELDS = (
    "department",
    "position",
    "employment_type",
    "payroll_type",
    "daily_rate",
    "monthly_basic",
    "monthly_allow",
    "schedule_template_id",
)
ACTIVE = ("APPLIED", "SCHEDULED")


def today_ph() -> date:
    return datetime.now(ZoneInfo("Asia/Manila")).date()


def _value(v):
    if v is None:
        return None
    try:
        return float(v) if not isinstance(v, (str, int)) else v
    except (TypeError, ValueError):
        return v


def snapshot(source) -> dict:
    return {field: _value(getattr(source, field, None)) for field in FIELDS}


def ensure_starting_row(db: Session, employee: Employee) -> None:
    """Employees added after the migration (new hire, applicant) get their
    HIRED row the first time their history is touched."""
    exists = (
        db.query(EmployeeJobChange.id)
        .filter(EmployeeJobChange.employee_id == employee.id)
        .first()
    )
    if exists:
        return
    now = datetime.utcnow()
    db.add(
        EmployeeJobChange(
            employee_id=employee.id,
            effective_date=employee.date_hired or today_ph(),
            kind="HIRED",
            status="APPLIED",
            reason="Starting record",
            created_at=now,
            applied_at=now,
            **{field: getattr(employee, field) for field in FIELDS},
        )
    )
    db.flush()


def _rows(db: Session, employee_ids=None):
    query = db.query(EmployeeJobChange).filter(EmployeeJobChange.status.in_(ACTIVE))
    if employee_ids is not None:
        query = query.filter(EmployeeJobChange.employee_id.in_(list(employee_ids) or [0]))
    return query.order_by(
        EmployeeJobChange.employee_id,
        EmployeeJobChange.effective_date,
        EmployeeJobChange.id,
    ).all()


def state_on(db: Session, employee: Employee, day: date) -> dict:
    """The employee's department / position / pay on `day`; falls back to
    the employee record when there's no history yet."""
    row = (
        db.query(EmployeeJobChange)
        .filter(
            EmployeeJobChange.employee_id == employee.id,
            EmployeeJobChange.status.in_(ACTIVE),
            EmployeeJobChange.effective_date <= day,
        )
        .order_by(EmployeeJobChange.effective_date.desc(), EmployeeJobChange.id.desc())
        .first()
    )
    return snapshot(row or employee)


def department_on(db: Session, employee: Employee | None, day) -> str | None:
    if employee is None:
        return None
    if isinstance(day, datetime):
        day = day.date()
    if not isinstance(day, date):
        return employee.department
    return state_on(db, employee, day)["department"]


def _apply(employee: Employee, row: EmployeeJobChange) -> None:
    for field in FIELDS:
        setattr(employee, field, getattr(row, field))


def apply_due_changes(db: Session) -> int:
    """Scheduled changes whose date has come: copy them onto the employee."""
    due = (
        db.query(EmployeeJobChange)
        .filter(
            EmployeeJobChange.status == "SCHEDULED",
            EmployeeJobChange.effective_date <= today_ph(),
        )
        .order_by(EmployeeJobChange.effective_date, EmployeeJobChange.id)
        .all()
    )
    for row in due:
        employee = db.get(Employee, row.employee_id)
        if employee:
            _apply(employee, row)
            sync_user_role(db, employee)
        row.status = "APPLIED"
        row.applied_at = datetime.utcnow()
    if due:
        db.commit()
    return len(due)


def _check(db: Session, employee: Employee, values: dict, effective: date, reason: str, allow_same: bool = False) -> dict:
    """The checks for a change; returns the full set of fields it gives."""
    from app.services.payroll_lock import locked_run

    ensure_starting_row(db, employee)
    reason = (reason or "").strip()
    if not reason:
        raise HTTPException(status_code=400, detail="Give the reason for the change.")
    if employee.date_hired and effective < employee.date_hired:
        raise HTTPException(status_code=400, detail="The effective date can't be before the date hired.")

    before = state_on(db, employee, effective)
    after = {**before, **{k: v for k, v in values.items() if k in FIELDS}}
    if not allow_same and snapshot_equal(before, after):
        raise HTTPException(status_code=400, detail="Nothing changed -- edit at least one field.")

    # Paid periods stay as paid: not into a locked cutoff of either side
    # (its department, or its payroll group).
    from app.services.payroll_groups import payroll_key

    for side in (before, after):
        dept = side["department"]
        run = locked_run(db, [dept, payroll_key(db, dept, side.get("payroll_type"))], effective)
        if run:
            raise HTTPException(
                status_code=409,
                detail=(
                    f"Payroll for {run.department} {run.period_start:%b %d}–"
                    f"{run.period_end:%b %d, %Y} is {run.status.lower()}; pick an "
                    "effective date after it."
                ),
            )

    same_day = (
        db.query(EmployeeJobChange)
        .filter(
            EmployeeJobChange.employee_id == employee.id,
            EmployeeJobChange.status.in_(ACTIVE),
            EmployeeJobChange.effective_date == effective,
        )
        .first()
    )
    if same_day and same_day.kind == "HIRED":
        raise HTTPException(status_code=400, detail="Pick a date after the date hired.")
    if same_day:
        raise HTTPException(
            status_code=400,
            detail="There's already a change on that date -- cancel it first or pick another date.",
        )
    return after


def record_change(db: Session, employee: Employee, values: dict, effective: date, reason: str, user) -> EmployeeJobChange:
    after = _check(db, employee, values, effective, reason)
    reason = reason.strip()
    is_future = effective > today_ph()
    now = datetime.utcnow()
    row = EmployeeJobChange(
        employee_id=employee.id,
        effective_date=effective,
        kind="CHANGE",
        status="SCHEDULED" if is_future else "APPLIED",
        reason=reason,
        created_by_user_id=user.id if user else None,
        created_at=now,
        applied_at=None if is_future else now,
        **after,
    )
    db.add(row)
    db.flush()
    if not is_future:
        # The employee record shows what's in effect today.
        _apply_current(db, employee)
    return row


def _apply_current(db: Session, employee: Employee) -> None:
    current = state_on(db, employee, today_ph())
    for field, value in current.items():
        setattr(employee, field, value)
    sync_user_role(db, employee)


# Login roles that follow the department (driver / helper departments ->
# Driver / Helper, others -> Employee). Office roles (superadmin, admin,
# coordinators, payroll, office) are set by hand on Users and never touched.
_DEPARTMENT_ROLES = {"driver", "helper", "employee"}


def sync_user_role(db: Session, employee: Employee) -> None:
    """The employee's login account(s) get the role of the department now
    in effect: CdcDriver / CpdcDriver -> Driver, CdcHelper / CpdcHelper ->
    Helper, any other -> Employee (app/services/user_roles.py)."""
    from app.models.user import User
    from app.services.user_roles import role_for_department

    wanted = role_for_department(employee.department)
    for user in db.query(User).filter(User.employee_id == employee.id):
        role = getattr(user.role, "value", user.role)
        if role in _DEPARTMENT_ROLES and role != wanted.value:
            user.role = wanted


def cancel_change(db: Session, employee: Employee, row: EmployeeJobChange) -> None:
    from app.services.payroll_lock import locked_run

    if row.kind == "HIRED":
        raise HTTPException(status_code=400, detail="The starting record can't be removed.")
    if row.status == "CANCELLED":
        return
    from app.services.payroll_groups import payroll_key

    prior = state_on(db, employee, row.effective_date - timedelta(days=1))
    for dept, ptype in ((row.department, row.payroll_type), (prior["department"], prior.get("payroll_type"))):
        run = locked_run(db, [dept, payroll_key(db, dept, ptype)], row.effective_date)
        if run:
            raise HTTPException(
                status_code=409,
                detail=f"Payroll for {run.department} covering that date is {run.status.lower()}.",
            )
    row.status = "CANCELLED"
    row.cancelled_at = datetime.utcnow()
    db.flush()
    _apply_current(db, employee)


def snapshot_equal(a: dict, b: dict) -> bool:
    def norm(v):
        if v in ("", None):
            return None
        try:
            return round(float(v), 2)
        except (TypeError, ValueError):
            return str(v).strip()

    return all(norm(a.get(f)) == norm(b.get(f)) for f in FIELDS)


def segments(db: Session, start: date, end: date, employee_ids=None) -> dict:
    """{employee_id: [{"from", "to", "is_last", **fields}]} -- the employee's
    spans within start..end, split wherever a change takes effect. Only
    employees that have history; others are one span of their record."""
    by_employee: dict[int, list] = {}
    for row in _rows(db, employee_ids):
        by_employee.setdefault(row.employee_id, []).append(row)

    result = {}
    for employee_id, rows in by_employee.items():
        spans = []
        for i, row in enumerate(rows):
            span_start = row.effective_date
            span_end = rows[i + 1].effective_date - timedelta(days=1) if i + 1 < len(rows) else end
            lo, hi = max(span_start, start), min(span_end, end)
            if lo > hi:
                continue
            spans.append({"from": lo.isoformat(), "to": hi.isoformat(), **snapshot(row)})
        # Merge back-to-back spans in the same department and pay.
        merged = []
        for span in spans:
            if merged and snapshot_equal(merged[-1], span):
                merged[-1]["to"] = span["to"]
            else:
                merged.append(span)
        for i, span in enumerate(merged):
            span["is_last"] = i == len(merged) - 1
        if merged:
            result[employee_id] = merged
    return result


# ---- Approval (app/services/hr_approvals.py) ------------------------------
import json as _json  # noqa: E402

DECIDED = ("PENDING", "REJECTED")


def requested_of(row: EmployeeJobChange) -> dict:
    try:
        data = _json.loads(row.requested or "{}")
    except ValueError:
        data = {}
    return data if isinstance(data, dict) else {}


def submit_change(
    db: Session, employee: Employee, values: dict, effective: date, reason: str, user, pay_change: bool = False
) -> EmployeeJobChange:
    """Saved as PENDING for the HR approver. pay_change: the encoder asks the
    approver to fill a new rate (they don't see rates), so it may have no
    other field changed."""
    after = _check(db, employee, values, effective, reason, allow_same=pay_change)
    requested = {k: v for k, v in values.items() if k in FIELDS}
    if pay_change:
        requested["pay_change"] = True
    row = EmployeeJobChange(
        employee_id=employee.id,
        effective_date=effective,
        kind="CHANGE",
        status="PENDING",
        reason=reason.strip(),
        created_by_user_id=user.id if user else None,
        created_at=datetime.utcnow(),
        requested=_json.dumps(requested, default=str),
        **after,
    )
    db.add(row)
    db.flush()
    return row


def approve_change(db: Session, employee: Employee, row: EmployeeJobChange, rates: dict, user) -> EmployeeJobChange:
    """Approve a PENDING change: the requested fields plus the rates the
    approver filled, checked again (a payroll may have locked since)."""
    if row.status != "PENDING":
        raise HTTPException(status_code=400, detail="This change was already decided.")
    values = {k: v for k, v in requested_of(row).items() if k in FIELDS}
    values.update({k: v for k, v in (rates or {}).items() if k in FIELDS and v is not None})
    after = _check(db, employee, values, row.effective_date, row.reason or "")
    now = datetime.utcnow()
    is_future = row.effective_date > today_ph()
    for field, value in after.items():
        setattr(row, field, value)
    row.status = "SCHEDULED" if is_future else "APPLIED"
    row.applied_at = None if is_future else now
    row.approved_by_user_id = user.id if user else None
    row.approved_at = now
    db.flush()
    if not is_future:
        _apply_current(db, employee)
    return row


def reject_change(row: EmployeeJobChange, user, note: str) -> EmployeeJobChange:
    if row.status != "PENDING":
        raise HTTPException(status_code=400, detail="This change was already decided.")
    note = (note or "").strip()
    if not note:
        raise HTTPException(status_code=400, detail="Give the reason for rejecting it.")
    row.status = "REJECTED"
    row.decision_note = note
    row.approved_by_user_id = user.id if user else None
    row.approved_at = datetime.utcnow()
    return row
