"""Adjustment runs on PAID pay runs (Payroll -> Pay Runs -> + Adjustment):
late items ("pahabol") paid right away instead of waiting for the next
payroll. The paid run stays as it is; the adjustment has its own lines
(+ addition / - deduction per employee) and its own short approval:

    DRAFT -> FOR_APPROVAL -> APPROVED -> PAID      (CANCELLED from Draft)

Steps use the pay run's Org Chart grants: Prepare (add lines, submit,
cancel), Approve (approve / return), Release (mark paid). Model:
app/models/payroll_adjustment.py."""

import json
from datetime import date, datetime
from decimal import Decimal

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy import func
from sqlalchemy.orm import Session

from app.core.database import get_db
from app.core.dependencies import get_current_user, require_role_or_module
from app.models.employees import Employee
from app.models.payroll_adjustment import PayrollAdjustmentLine, PayrollAdjustmentRun
from app.models.payroll_run import PayrollRun
from app.models.user import User
from app.services.payroll_lock import (
    PAYROLL_APPROVE,
    PAYROLL_PREPARE,
    PAYROLL_RELEASE,
    can_payroll,
    ensure_can_payroll,
)
from app.services.payroll_scope import allowed_payroll_groups, ensure_payroll_allowed
from app.utils.user_display import display_name

router = APIRouter(prefix="/payroll-adjustments", tags=["Payroll Adjustments"])

_require_payroll = require_role_or_module(roles=["admin"], module_key="payroll.payroll")

# action -> (from statuses, to status, Org Chart step, stamp, note needed)
TRANSITIONS = {
    "submit": (("DRAFT",), "FOR_APPROVAL", PAYROLL_PREPARE, "submitted", False),
    "return": (("FOR_APPROVAL", "APPROVED"), "DRAFT", PAYROLL_APPROVE, None, True),
    "approve": (("FOR_APPROVAL",), "APPROVED", PAYROLL_APPROVE, "approved", False),
    "mark_paid": (("APPROVED",), "PAID", PAYROLL_RELEASE, "paid", False),
    "cancel": (("DRAFT",), "CANCELLED", PAYROLL_PREPARE, None, False),
}


def _signed(line: PayrollAdjustmentLine) -> Decimal:
    amount = Decimal(line.amount or 0)
    return -amount if line.kind == "DEDUCT" else amount


def _name(employee: Employee | None) -> str:
    if employee is None:
        return "-"
    return " ".join(p for p in (employee.first_name, employee.last_name) if p) or f"#{employee.id}"


def _users(db: Session, ids) -> dict:
    ids = {i for i in ids if i}
    if not ids:
        return {}
    return {u.id: display_name(u) for u in db.query(User).filter(User.id.in_(ids))}


def _summary(run: PayrollAdjustmentRun, names: dict) -> dict:
    return {
        "id": run.id,
        "payroll_run_id": run.payroll_run_id,
        "department": run.department,
        "cutoff_period": run.cutoff_period,
        "number": run.number,
        "label": f"Adjustment #{run.number}",
        "pay_date": run.pay_date.isoformat() if run.pay_date else None,
        "note": run.note,
        "status": run.status,
        "total": float(run.total or 0),
        "line_count": len(run.lines),
        "employee_count": len({l.employee_id for l in run.lines}),
        "created_by": names.get(run.created_by),
        "created_at": run.created_at.isoformat() + "Z" if run.created_at else None,
        "approved_by": names.get(run.approved_by),
        "paid_by": names.get(run.paid_by),
        "paid_at": run.paid_at.isoformat() + "Z" if run.paid_at else None,
        "return_note": run.return_note,
    }


def _log(run: PayrollAdjustmentRun, action: str, user: User, note: str | None = None):
    entries = json.loads(run.log or "[]")
    entries.append(
        {
            "action": action,
            "status": run.status,
            "by": display_name(user),
            "at": datetime.utcnow().isoformat() + "Z",
            "note": note,
        }
    )
    run.log = json.dumps(entries)


def _recount(run: PayrollAdjustmentRun):
    run.total = sum((_signed(l) for l in run.lines), Decimal("0"))


def _get(db: Session, run_id: int, user: User) -> PayrollAdjustmentRun:
    run = db.get(PayrollAdjustmentRun, run_id)
    if not run:
        raise HTTPException(status_code=404, detail="Adjustment run not found.")
    ensure_payroll_allowed(db, user, run.department)
    return run


def _employees_of(run: PayrollRun) -> list[dict]:
    """Who was on the paid run (its snapshot), for the employee picker."""
    try:
        rows = json.loads(run.snapshot or "{}").get("rows") or []
    except ValueError:
        rows = []
    seen, out = set(), []
    for row in rows:
        emp = row.get("employee") or {}
        if emp.get("id") in seen or emp.get("id") is None:
            continue
        seen.add(emp["id"])
        out.append(
            {
                "id": emp["id"],
                "name": f"{emp.get('first_name', '')} {emp.get('last_name', '')}".strip(),
            }
        )
    return sorted(out, key=lambda e: e["name"].lower())


def _detail(db: Session, run: PayrollAdjustmentRun, user: User) -> dict:
    parent = db.get(PayrollRun, run.payroll_run_id)
    names = _users(db, [run.created_by, run.approved_by, run.paid_by, *(l.created_by for l in run.lines)])
    employees = {e.id: e for e in db.query(Employee).filter(Employee.id.in_({l.employee_id for l in run.lines}))}
    return {
        **_summary(run, names),
        "parent": {
            "status": parent.status if parent else None,
            "period_start": parent.period_start.isoformat() if parent else None,
            "period_end": parent.period_end.isoformat() if parent else None,
            "pay_date": parent.pay_date.isoformat() if parent and parent.pay_date else None,
        },
        "lines": [
            {
                "id": l.id,
                "employee_id": l.employee_id,
                "employee": _name(employees.get(l.employee_id)),
                "kind": l.kind,
                "description": l.description,
                "amount": float(l.amount or 0),
                "signed": float(_signed(l)),
                "created_by": names.get(l.created_by),
            }
            for l in run.lines
        ],
        "employees": _employees_of(parent) if parent else [],
        "log": json.loads(run.log or "[]"),
        "can": {
            "prepare": can_payroll(db, user, PAYROLL_PREPARE),
            "approve": can_payroll(db, user, PAYROLL_APPROVE),
            "release": can_payroll(db, user, PAYROLL_RELEASE),
        },
    }


@router.get("")
def list_adjustment_runs(
    db: Session = Depends(get_db),
    current_user: User = Depends(_require_payroll),
):
    """Every adjustment run (no lines), for the Pay Runs list."""
    runs = db.query(PayrollAdjustmentRun).order_by(PayrollAdjustmentRun.id).all()
    allowed = allowed_payroll_groups(db, current_user)
    if allowed is not None:
        runs = [r for r in runs if r.department in allowed]
    names = _users(db, [u for r in runs for u in (r.created_by, r.approved_by, r.paid_by)])
    return [_summary(r, names) for r in runs]


class CreateIn(BaseModel):
    department: str
    cutoff_period: str
    pay_date: date | None = None
    note: str | None = None


@router.post("")
def create_adjustment_run(
    payload: CreateIn,
    db: Session = Depends(get_db),
    current_user: User = Depends(_require_payroll),
):
    ensure_can_payroll(db, current_user, PAYROLL_PREPARE)
    ensure_payroll_allowed(db, current_user, payload.department)
    parent = (
        db.query(PayrollRun)
        .filter(
            PayrollRun.department == payload.department,
            PayrollRun.cutoff_period == payload.cutoff_period,
        )
        .first()
    )
    if not parent:
        raise HTTPException(status_code=404, detail="Pay run not found.")
    if parent.status != "PAID":
        raise HTTPException(
            status_code=409,
            detail="An adjustment run is only for a paid pay run. Fix this one before it's paid.",
        )
    number = (
        db.query(func.max(PayrollAdjustmentRun.number))
        .filter(PayrollAdjustmentRun.payroll_run_id == parent.id)
        .scalar()
        or 0
    ) + 1
    run = PayrollAdjustmentRun(
        payroll_run_id=parent.id,
        department=parent.department,
        cutoff_period=parent.cutoff_period,
        number=number,
        pay_date=payload.pay_date,
        note=(payload.note or "").strip()[:255] or None,
        status="DRAFT",
        total=0,
        created_by=current_user.id,
        created_at=datetime.utcnow(),
    )
    db.add(run)
    db.flush()
    _log(run, "create", current_user)
    db.commit()
    db.refresh(run)
    return _detail(db, run, current_user)


@router.get("/mine")
def my_adjustments(
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """The logged-in employee's lines on PAID adjustment runs, newest first
    (shown on My Payslips)."""
    if not current_user.employee_id:
        return []
    lines = (
        db.query(PayrollAdjustmentLine)
        .join(PayrollAdjustmentRun, PayrollAdjustmentRun.id == PayrollAdjustmentLine.run_id)
        .filter(
            PayrollAdjustmentLine.employee_id == current_user.employee_id,
            PayrollAdjustmentRun.status == "PAID",
        )
        .order_by(PayrollAdjustmentRun.paid_at.desc(), PayrollAdjustmentLine.id)
        .all()
    )
    out: dict[int, dict] = {}
    for line in lines:
        run = line.run
        entry = out.setdefault(
            run.id,
            {
                "id": run.id,
                "label": f"Adjustment #{run.number}",
                "payroll": run.department,
                "cutoff_period": run.cutoff_period,
                "pay_date": run.pay_date.isoformat() if run.pay_date else None,
                "paid_at": run.paid_at.isoformat() + "Z" if run.paid_at else None,
                "lines": [],
                "total": 0.0,
            },
        )
        entry["lines"].append(
            {"kind": line.kind, "description": line.description, "amount": float(line.amount or 0)}
        )
        entry["total"] += float(_signed(line))
    return list(out.values())


@router.get("/{run_id}")
def get_adjustment_run(
    run_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(_require_payroll),
):
    return _detail(db, _get(db, run_id, current_user), current_user)


class RunEditIn(BaseModel):
    pay_date: date | None = None
    note: str | None = None


@router.patch("/{run_id}")
def edit_adjustment_run(
    run_id: int,
    payload: RunEditIn,
    db: Session = Depends(get_db),
    current_user: User = Depends(_require_payroll),
):
    ensure_can_payroll(db, current_user, PAYROLL_PREPARE)
    run = _get(db, run_id, current_user)
    if run.status != "DRAFT":
        raise HTTPException(status_code=409, detail="Only a draft adjustment can be changed.")
    run.pay_date = payload.pay_date
    run.note = (payload.note or "").strip()[:255] or None
    db.commit()
    return _detail(db, run, current_user)


class LineIn(BaseModel):
    employee_id: int
    kind: str = "ADD"
    description: str
    amount: float


@router.post("/{run_id}/lines")
def add_line(
    run_id: int,
    payload: LineIn,
    db: Session = Depends(get_db),
    current_user: User = Depends(_require_payroll),
):
    ensure_can_payroll(db, current_user, PAYROLL_PREPARE)
    run = _get(db, run_id, current_user)
    if run.status != "DRAFT":
        raise HTTPException(status_code=409, detail="Lines can only be added while it's a draft.")
    if payload.kind not in ("ADD", "DEDUCT"):
        raise HTTPException(status_code=400, detail="Pick Addition or Deduction.")
    description = (payload.description or "").strip()[:255]
    if not description:
        raise HTTPException(status_code=400, detail="Say what the line is for (e.g. Late trip Dec 14).")
    if payload.amount is None or payload.amount <= 0 or payload.amount > 1_000_000:
        raise HTTPException(status_code=400, detail="Enter an amount above 0.")
    if not db.get(Employee, payload.employee_id):
        raise HTTPException(status_code=400, detail="Employee not found.")
    run.lines.append(
        PayrollAdjustmentLine(
            employee_id=payload.employee_id,
            kind=payload.kind,
            description=description,
            amount=Decimal(str(round(payload.amount, 2))),
            created_by=current_user.id,
            created_at=datetime.utcnow(),
        )
    )
    db.flush()
    _recount(run)
    db.commit()
    db.refresh(run)
    return _detail(db, run, current_user)


@router.delete("/{run_id}/lines/{line_id}")
def delete_line(
    run_id: int,
    line_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(_require_payroll),
):
    ensure_can_payroll(db, current_user, PAYROLL_PREPARE)
    run = _get(db, run_id, current_user)
    if run.status != "DRAFT":
        raise HTTPException(status_code=409, detail="Lines can only be removed while it's a draft.")
    line = next((l for l in run.lines if l.id == line_id), None)
    if not line:
        raise HTTPException(status_code=404, detail="Line not found.")
    run.lines.remove(line)
    db.flush()
    _recount(run)
    db.commit()
    db.refresh(run)
    return _detail(db, run, current_user)


class TransitionIn(BaseModel):
    action: str
    note: str | None = None


@router.post("/{run_id}/transition")
def transition_adjustment_run(
    run_id: int,
    payload: TransitionIn,
    db: Session = Depends(get_db),
    # A Finance approver may have Payroll view-only plus the step grant.
    current_user: User = Depends(get_current_user),
):
    if payload.action not in TRANSITIONS:
        raise HTTPException(status_code=400, detail="Unknown action.")
    allowed_from, new_status, step, stamp, needs_note = TRANSITIONS[payload.action]
    ensure_can_payroll(db, current_user, step)
    run = _get(db, run_id, current_user)
    note = (payload.note or "").strip() or None
    if needs_note and not note:
        raise HTTPException(status_code=400, detail="Please give a reason.")
    if run.status not in allowed_from:
        raise HTTPException(
            status_code=409,
            detail=f"This adjustment is {run.status.replace('_', ' ').lower()}; it can't be moved that way.",
        )
    if payload.action == "submit" and not run.lines:
        raise HTTPException(status_code=400, detail="Add at least one line first.")

    run.status = new_status
    if stamp:
        setattr(run, f"{stamp}_at", datetime.utcnow())
        setattr(run, f"{stamp}_by", current_user.id)
    if payload.action == "return":
        run.return_note = note
        run.submitted_at = run.submitted_by = None
        run.approved_at = run.approved_by = None
    _log(run, payload.action, current_user, note)
    db.commit()
    db.refresh(run)
    return _detail(db, run, current_user)
