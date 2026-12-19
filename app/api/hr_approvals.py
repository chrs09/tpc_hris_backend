"""HR Approvals page + bell: new hires sent by HR (Applicants -> Send for
approval) and Work History changes entered by someone who isn't the HR
approver. The approver (Org Chart HRIS -> Employees -> "Approve new hires
and Work History changes", or a superadmin) fills the rate and converts /
approves, or rejects with a reason. Admin department rates are
superadmin-only. Rules: app/services/hr_approvals.py."""

from datetime import datetime
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy.orm import Session, joinedload

from app.core.database import get_db
from app.core.dependencies import get_current_user
from app.models.employee_job_change import EmployeeJobChange
from app.models.employees import Employee
from app.models.new_hire_request import NewHireRequest
from app.models.user import User
from app.schemas.applicant import ConvertApplicantRequest
from app.services import hr_approvals, job_history

router = APIRouter(prefix="/hr-approvals", tags=["HR Approvals"])

PAY_FIELDS = ("daily_rate", "monthly_basic", "monthly_allow")


def _require_approver(
    db: Session = Depends(get_db), current_user: User = Depends(get_current_user)
) -> User:
    if not hr_approvals.is_approver(db, current_user):
        hr_approvals.ensure_can_approve(db, current_user)
    return current_user


def _name(first, last) -> str:
    return f"{first or ''} {last or ''}".strip() or "--"


def _money(value):
    return float(value) if value is not None else None


def _hire_item(db: Session, row: NewHireRequest, user: User) -> dict:
    applicant = row.applicant
    sees = hr_approvals.can_set_rate(db, user, row.department)
    item = {
        "id": row.id,
        "kind": "new_hire",
        "status": row.status,
        "applicant_id": row.applicant_id,
        "name": _name(applicant.first_name, applicant.last_name) if applicant else "--",
        "email": applicant.email if applicant else None,
        "position_applied": applicant.position_applied if applicant else None,
        "department": row.department,
        "position": row.position,
        "start_date": row.start_date.isoformat() if row.start_date else None,
        "employment_type": row.employment_type,
        "payroll_type": row.payroll_type,
        "schedule_template_id": row.schedule_template_id,
        "schedule_template_name": row.schedule_template.name if row.schedule_template else None,
        "note": row.note,
        "requested_by": row.requested_by.username if row.requested_by else None,
        "requested_at": row.requested_at.isoformat() + "Z" if row.requested_at else None,
        "decided_by": row.decided_by.username if row.decided_by else None,
        "decided_at": row.decided_at.isoformat() + "Z" if row.decided_at else None,
        "decision_note": row.decision_note,
        "employee_id": row.employee_id,
        "needs_superadmin": hr_approvals.is_admin_department(row.department),
        "can_decide": hr_approvals.can_approve(db, user, row.department, pay=True),
        "can_set_rate": sees,
    }
    if sees:
        item.update({f: _money(getattr(row, f)) for f in PAY_FIELDS})
    return item


def _change_item(db: Session, row: EmployeeJobChange, user: User) -> dict:
    employee = row.employee
    requested = job_history.requested_of(row)
    pay_change = bool(requested.get("pay_change")) or any(f in requested for f in PAY_FIELDS)
    departments = (row.department, employee.department if employee else None)
    sees = hr_approvals.can_set_rate(db, user, *departments)
    before = job_history.state_on(db, employee, row.effective_date) if employee else {}
    after = job_history.snapshot(row)
    if not sees:
        for side in (before, after):
            for f in PAY_FIELDS:
                side.pop(f, None)
    return {
        "id": row.id,
        "kind": "job_change",
        "status": row.status,
        "employee_id": row.employee_id,
        "name": _name(employee.first_name, employee.last_name) if employee else "--",
        "effective_date": row.effective_date.isoformat(),
        "reason": row.reason,
        "pay_change": pay_change,
        "requested": [k for k in requested if k in job_history.FIELDS],
        "before": before,
        "after": after,
        "requested_by": row.created_by.username if row.created_by else None,
        "requested_at": row.created_at.isoformat() + "Z" if row.created_at else None,
        "decided_by": row.approved_by.username if row.approved_by else None,
        "decided_at": row.approved_at.isoformat() + "Z" if row.approved_at else None,
        "decision_note": row.decision_note,
        "needs_superadmin": pay_change and any(hr_approvals.is_admin_department(d) for d in departments),
        "can_decide": hr_approvals.can_approve(db, user, *departments, pay=pay_change),
        "can_set_rate": sees,
    }


@router.get("")
def list_approvals(db: Session = Depends(get_db), current_user: User = Depends(_require_approver)):
    hires = (
        db.query(NewHireRequest)
        .options(joinedload(NewHireRequest.applicant))
        .filter(NewHireRequest.status == "PENDING")
        .order_by(NewHireRequest.requested_at.asc())
        .all()
    )
    changes = (
        db.query(EmployeeJobChange)
        .options(joinedload(EmployeeJobChange.employee))
        .filter(EmployeeJobChange.status == "PENDING")
        .order_by(EmployeeJobChange.created_at.asc())
        .all()
    )
    recent_hires = (
        db.query(NewHireRequest)
        .filter(NewHireRequest.status.in_(("CONVERTED", "REJECTED")))
        .order_by(NewHireRequest.decided_at.desc())
        .limit(15)
        .all()
    )
    recent_changes = (
        db.query(EmployeeJobChange)
        .filter(
            EmployeeJobChange.requested.isnot(None),
            EmployeeJobChange.approved_at.isnot(None),
        )
        .order_by(EmployeeJobChange.approved_at.desc())
        .limit(15)
        .all()
    )
    recent = [_hire_item(db, r, current_user) for r in recent_hires] + [
        _change_item(db, r, current_user) for r in recent_changes
    ]
    recent.sort(key=lambda r: r["decided_at"] or "", reverse=True)
    return {
        "new_hires": [_hire_item(db, r, current_user) for r in hires],
        "job_changes": [_change_item(db, r, current_user) for r in changes],
        "recent": recent[:20],
    }


@router.get("/waiting")
def waiting_for_me(db: Session = Depends(get_db), current_user: User = Depends(get_current_user)):
    """The bell: what waits on me. Goes away once approved or rejected."""
    if not (hr_approvals.is_superadmin(current_user) or hr_approvals.is_approver(db, current_user)):
        return []
    others = hr_approvals.anyone_else_approves(db)
    items = []
    for row in (
        db.query(NewHireRequest)
        .options(joinedload(NewHireRequest.applicant))
        .filter(NewHireRequest.status == "PENDING")
        .order_by(NewHireRequest.requested_at.asc())
    ):
        if not hr_approvals.waits_on(db, current_user, row.department, pay=True, others=others):
            continue
        applicant = row.applicant
        name = _name(applicant.first_name, applicant.last_name) if applicant else "A new hire"
        items.append(
            {
                "id": f"hire:{row.id}",
                "step": "new_hire",
                "message": f"{name} ({row.department}, starts {row.start_date:%b %d}) is waiting for the rate and final conversion.",
                "since": row.requested_at.isoformat() + "Z" if row.requested_at else None,
            }
        )
    for row in (
        db.query(EmployeeJobChange)
        .options(joinedload(EmployeeJobChange.employee))
        .filter(EmployeeJobChange.status == "PENDING")
        .order_by(EmployeeJobChange.created_at.asc())
    ):
        employee = row.employee
        requested = job_history.requested_of(row)
        pay = bool(requested.get("pay_change"))
        departments = (row.department, employee.department if employee else None)
        if not hr_approvals.waits_on(db, current_user, *departments, pay=pay, others=others):
            continue
        name = _name(employee.first_name, employee.last_name) if employee else "An employee"
        items.append(
            {
                "id": f"change:{row.id}",
                "step": "pay_change" if pay else "job_change",
                "message": (
                    f"{name}: Work History change from {row.effective_date:%b %d, %Y}"
                    f"{' (rate to fill)' if pay else ''} is waiting for your approval."
                ),
                "since": row.created_at.isoformat() + "Z" if row.created_at else None,
            }
        )
    return items


class RatesIn(BaseModel):
    daily_rate: Optional[float] = None
    monthly_basic: Optional[float] = None
    monthly_allow: Optional[float] = None


class RejectIn(BaseModel):
    note: str


@router.post("/new-hires/{request_id}/convert")
def convert_new_hire(
    request_id: int,
    payload: ConvertApplicantRequest,
    db: Session = Depends(get_db),
    current_user: User = Depends(_require_approver),
):
    """The final conversion, with the rate. Department / position / start
    date may be corrected here."""
    from app.api.admin.applicants import do_convert

    row = db.query(NewHireRequest).filter(NewHireRequest.id == request_id).first()
    if not row:
        raise HTTPException(status_code=404, detail="Request not found.")
    if row.status != "PENDING":
        raise HTTPException(status_code=400, detail="This request was already decided.")
    department = (payload.department or row.department or "").strip()
    hr_approvals.ensure_can_approve(db, current_user, row.department, department, pay=True)
    data = payload.model_dump()
    data["department"] = department
    for field in ("position", "employment_type", "payroll_type", "schedule_template_id"):
        if data.get(field) in (None, ""):
            data[field] = getattr(row, field)
    data["start_date"] = data.get("start_date") or row.start_date
    if not hr_approvals.can_set_rate(db, current_user, department):
        for field in PAY_FIELDS:
            data[field] = None
    for field in PAY_FIELDS:
        if data.get(field) is not None and data[field] < 0:
            raise HTTPException(status_code=400, detail="Rates can't be negative.")
    return do_convert(db, row.applicant_id, ConvertApplicantRequest(**data), current_user)


@router.post("/new-hires/{request_id}/reject")
def reject_new_hire(
    request_id: int,
    payload: RejectIn,
    db: Session = Depends(get_db),
    current_user: User = Depends(_require_approver),
):
    row = db.query(NewHireRequest).filter(NewHireRequest.id == request_id).first()
    if not row:
        raise HTTPException(status_code=404, detail="Request not found.")
    if row.status != "PENDING":
        raise HTTPException(status_code=400, detail="This request was already decided.")
    hr_approvals.ensure_can_approve(db, current_user, row.department, pay=True)
    note = (payload.note or "").strip()
    if not note:
        raise HTTPException(status_code=400, detail="Give the reason for rejecting it.")
    row.status = "REJECTED"
    row.decision_note = note
    row.decided_by_user_id = current_user.id
    row.decided_at = datetime.utcnow()
    db.commit()
    return {"message": "Rejected. HR can fix it and send it again."}


def _pending_change(db: Session, change_id: int) -> tuple[EmployeeJobChange, Employee]:
    row = db.query(EmployeeJobChange).filter(EmployeeJobChange.id == change_id).first()
    if not row or not row.employee:
        raise HTTPException(status_code=404, detail="Change not found.")
    return row, row.employee


@router.post("/job-changes/{change_id}/approve")
def approve_job_change(
    change_id: int,
    payload: RatesIn,
    db: Session = Depends(get_db),
    current_user: User = Depends(_require_approver),
):
    row, employee = _pending_change(db, change_id)
    requested = job_history.requested_of(row)
    rates = {f: getattr(payload, f) for f in PAY_FIELDS if getattr(payload, f) is not None}
    if any(v < 0 for v in rates.values()):
        raise HTTPException(status_code=400, detail="Rates can't be negative.")
    departments = (row.department, employee.department)
    pay = bool(requested.get("pay_change")) or bool(rates)
    hr_approvals.ensure_can_approve(db, current_user, *departments, pay=pay)
    if not hr_approvals.can_set_rate(db, current_user, *departments):
        rates = {}
    job_history.approve_change(db, employee, row, rates, current_user)
    employee.updated_by_user_id = current_user.id
    db.commit()
    return {"message": "Approved.", "status": row.status}


@router.post("/job-changes/{change_id}/reject")
def reject_job_change(
    change_id: int,
    payload: RejectIn,
    db: Session = Depends(get_db),
    current_user: User = Depends(_require_approver),
):
    row, employee = _pending_change(db, change_id)
    requested = job_history.requested_of(row)
    hr_approvals.ensure_can_approve(
        db, current_user, row.department, employee.department, pay=bool(requested.get("pay_change"))
    )
    job_history.reject_change(row, current_user, payload.note)
    db.commit()
    return {"message": "Rejected."}
