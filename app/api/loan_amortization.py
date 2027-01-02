# app/api/loan_amortization.py
#
# HRIS -> Loan Amortization: SSS and Pag-IBIG loans that payroll pays
# down. Admin or anyone granted hris.loan_amortization enters the
# amount borrowed, the monthly amortization and the terms; the pay run
# (Deductions step) then takes the amortization each cutoff
# (app/services/loan_payroll.py).
#
# Documents: any number of files per loan (loan application, SSS / Pag-IBIG
# statement, disclosure ...) kept in tpc_files (entity "employee_loan",
# stored under uploads/loans/<loan id>/, served as signed links).
#
# Approval (Org Chart): a loan entered by anyone but a superadmin waits
# as PENDING -- hidden from the list and from payroll -- until the heads
# with "Loan Amortization" ticked approve it, from the encoder's unit up
# (the last head's approval makes it ACTIVE). Editing an approved loan
# applies right away and is only logged in its history (12/22; changes
# filed for approval before then can still be approved / rejected).
# No head set up on the chart -> a superadmin approves.
# Approvers and the encoder get a bell notice (GET /alerts).

import json
from datetime import date, datetime

from fastapi import APIRouter, Body, Depends, File as UploadField, HTTPException, Query, UploadFile
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from app.core.database import get_db
from app.core.dependencies import get_current_user, require_role_or_module
from app.models.employee_loan import (
    LOAN_TYPES,
    SCHEDULES,
    EmployeeLoan,
    EmployeeLoanLog,
    EmployeeLoanPayment,
)
from app.models.employees import Employee
from app.models.files import File
from app.models.notification import Notification
from app.models.user import User
from app.services.approval_chain import (
    acting_index,
    append_log,
    describe_chain,
    dump_chain,
    effective_step,
    load_json_list,
    log_skipped,
    resolve_chain,
)
from app.services import closing_period as P
from app.services.loan_payroll import _money, paid_by_loan, total_payable
from app.utils.timezone import utc_to_ph
from app.utils.user_display import display_name

router = APIRouter(prefix="/loan-amortization", tags=["Loan Amortization"])

MODULE = "hris.loan_amortization"
DOC_ENTITY = "employee_loan"
DOC_TYPE = "LOAN_DOCUMENT"
DOC_EXTENSIONS = {"pdf", "jpg", "jpeg", "png", "webp", "heic", "doc", "docx", "xls", "xlsx"}
DOC_MAX_BYTES = 10 * 1024 * 1024
DOC_MAX_FILES = 10
_require_view = require_role_or_module(roles=["admin"], module_key=MODULE)
KIND = "loan_amortization"
NOTICE_TYPE = "LOAN_APPROVAL"
# Waiting for approval or turned down: not in the loan list, not deducted.
UNAPPROVED = ("PENDING", "REJECTED")


def _ensure_can_edit(db: Session, user: User):
    from app.core.dependencies import has_editable_grant

    role = user.role.value if hasattr(user.role, "value") else user.role
    if role in ("superadmin", "admin") or has_editable_grant(db, user, [MODULE]):
        return
    raise HTTPException(status_code=403, detail="You can view this page but not edit it.")


def _name(emp: Employee | None) -> str:
    if emp is None:
        return "Unknown employee"
    return f"{emp.last_name}, {emp.first_name}" + (f" {emp.suffix}" if emp.suffix else "")


def _row(loan: EmployeeLoan, emp: Employee | None, paid: float, payments: int, last_paid=None) -> dict:
    payable = float(total_payable(loan))
    opening = float(loan.opening_paid or 0)
    total_paid = round(opening + paid, 2)
    balance = round(max(payable - total_paid, 0), 2)
    monthly = float(loan.monthly_amortization or 0)
    months_paid = round(total_paid / monthly, 1) if monthly else 0
    status = loan.status
    if status == "ACTIVE" and balance <= 0:
        status = "PAID"
    return {
        "id": loan.id,
        "employee_id": loan.employee_id,
        "employee_name": _name(emp),
        "department": emp.department if emp else None,
        "loan_type": loan.loan_type,
        "reference_no": loan.reference_no,
        "loan_amount": float(loan.loan_amount or 0),
        "monthly_amortization": monthly,
        "terms_months": loan.terms_months,
        "start_date": loan.start_date.isoformat() if loan.start_date else None,
        "deduct_schedule": loan.deduct_schedule,
        "opening_paid": opening,
        "notes": loan.notes,
        "total_payable": round(payable, 2),
        "total_paid": total_paid,
        "balance": balance,
        "months_paid": months_paid,
        "months_left": max(round(loan.terms_months - months_paid, 1), 0),
        "payments": payments,
        "last_paid_cutoff": last_paid,
        "status": status,  # PENDING | ACTIVE | PAID | CANCELLED | REJECTED
        "documents": 0,
        # A change to this loan is waiting for approval.
        "change_pending": bool(loan.pending_changes),
    }


def _rows(db: Session, loans: list[EmployeeLoan]) -> list[dict]:
    ids = [l.id for l in loans]
    other, _ = paid_by_loan(db, ids)
    counts: dict[int, int] = {}
    last: dict[int, str] = {}
    for p in db.query(EmployeeLoanPayment).filter(EmployeeLoanPayment.loan_id.in_(ids or [0])):
        counts[p.loan_id] = counts.get(p.loan_id, 0) + 1
        if p.cutoff_period and p.cutoff_period > last.get(p.loan_id, ""):
            last[p.loan_id] = p.cutoff_period
    emp_ids = {l.employee_id for l in loans}
    emps = {e.id: e for e in db.query(Employee).filter(Employee.id.in_(emp_ids or [0]))}
    docs: dict[int, int] = {}
    for (entity_id,) in db.query(File.entity_id).filter(
        File.entity_type == DOC_ENTITY, File.entity_id.in_(ids or [0])
    ):
        docs[entity_id] = docs.get(entity_id, 0) + 1
    return [
        {
            **_row(l, emps.get(l.employee_id), float(other[l.id]), counts.get(l.id, 0), last.get(l.id)),
            "documents": docs.get(l.id, 0),
        }
        for l in loans
    ]


@router.get("")
def list_loans(
    loan_type: str | None = Query(None),
    db: Session = Depends(get_db),
    current_user: User = Depends(_require_view),
):
    q = db.query(EmployeeLoan).filter(EmployeeLoan.status.notin_(UNAPPROVED))
    if loan_type:
        q = q.filter(EmployeeLoan.loan_type == loan_type)
    return _rows(db, q.order_by(EmployeeLoan.created_at.desc(), EmployeeLoan.id.desc()).all())


@router.get("/employees")
def loan_employees(
    db: Session = Depends(get_db),
    current_user: User = Depends(_require_view),
):
    """Active employees for the Add loan picker."""
    emps = (
        db.query(Employee)
        .filter(Employee.is_active == 1)
        .order_by(Employee.last_name, Employee.first_name)
        .all()
    )
    return [{"id": e.id, "name": _name(e), "department": e.department} for e in emps]


class LoanIn(BaseModel):
    employee_id: int
    loan_type: str
    reference_no: str | None = None
    loan_amount: float = Field(gt=0)
    monthly_amortization: float = Field(gt=0)
    terms_months: int = Field(gt=0, le=600)
    start_date: date
    deduct_schedule: str = "SPLIT"
    opening_paid: float = Field(0, ge=0)
    notes: str | None = None


def _validate(payload: LoanIn):
    if payload.loan_type not in LOAN_TYPES:
        raise HTTPException(status_code=400, detail="Loan type must be SSS or Pag-IBIG.")
    if payload.deduct_schedule not in SCHEDULES:
        raise HTTPException(status_code=400, detail="Unknown deduction schedule.")
    if payload.opening_paid > payload.monthly_amortization * payload.terms_months:
        raise HTTPException(status_code=400, detail="Already paid is more than the loan's total.")


def _apply(loan: EmployeeLoan, payload: LoanIn):
    loan.employee_id = payload.employee_id
    loan.loan_type = payload.loan_type
    loan.reference_no = (payload.reference_no or "").strip()[:60] or None
    loan.loan_amount = round(payload.loan_amount, 2)
    loan.monthly_amortization = round(payload.monthly_amortization, 2)
    loan.terms_months = payload.terms_months
    loan.start_date = payload.start_date.replace(day=1)
    loan.deduct_schedule = payload.deduct_schedule
    loan.opening_paid = round(payload.opening_paid or 0, 2)
    loan.notes = (payload.notes or "").strip()[:300] or None


def _one(db: Session, loan: EmployeeLoan) -> dict:
    return _rows(db, [loan])[0]


@router.post("")
def create_loan(
    payload: LoanIn,
    db: Session = Depends(get_db),
    current_user: User = Depends(_require_view),
):
    _ensure_can_edit(db, current_user)
    _validate(payload)
    if db.get(Employee, payload.employee_id) is None:
        raise HTTPException(status_code=404, detail="Employee not found.")
    direct = _is_superadmin(current_user)
    loan = EmployeeLoan(created_by=current_user.id, status="ACTIVE" if direct else "PENDING")
    _apply(loan, payload)
    db.add(loan)
    db.flush()
    _log(db, loan, current_user, "added", _snapshot(db, payload),
         None if direct else "Waiting for approval.")
    if direct:
        db.commit()
        db.refresh(loan)
        return {**_one(db, loan), "message": "Loan added. Payroll starts deducting it from the start month."}
    who = _route(db, loan, current_user, "filed")
    _notify(db, _turn_ids(db, loan), f"{_actor(current_user)} added {_loan_label(db, loan)} -- waiting for your approval.", loan)
    db.commit()
    db.refresh(loan)
    return {**_one(db, loan), "message": f"Loan sent to {who} for approval."}


def _get(db: Session, loan_id: int) -> EmployeeLoan:
    loan = db.get(EmployeeLoan, loan_id)
    if loan is None:
        raise HTTPException(status_code=404, detail="Loan not found.")
    return loan


# The loan's own record. Monthly amortization, schedule and notes only
# affect payrolls still to come, so they can change after the month closes.
BOOKED_FIELDS = ("employee_id", "loan_type", "loan_amount", "start_date", "opening_paid")


def _ensure_month_open(db: Session, loan: EmployeeLoan, changes: dict | None = None) -> None:
    """A loan added in a month Finance closed: no delete, and no change to
    its BOOKED_FIELDS. `changes` = the new values (None = delete)."""
    if loan.status in UNAPPROVED and changes is not None:
        return
    if changes is not None:
        booked = {f: changes[f] for f in BOOKED_FIELDS if f in changes}
        if not _diff(db, loan, booked):
            return
    P.ensure_open(db, loan.created_at, "a loan")


@router.put("/{loan_id}")
def update_loan(
    loan_id: int,
    payload: LoanIn,
    db: Session = Depends(get_db),
    current_user: User = Depends(_require_view),
):
    _ensure_can_edit(db, current_user)
    _validate(payload)
    loan = _get(db, loan_id)
    _check_fixed_fields(db, loan, payload)

    changed = _diff(db, loan, _payload_json(payload))
    _ensure_month_open(db, loan, _payload_json(payload))
    if _is_superadmin(current_user):
        _log(db, loan, current_user, "edited", changed,
             "Replaced the change that was waiting for approval." if loan.pending_changes else None)
        _apply(loan, payload)
        if loan.pending_changes:
            # Replaces the change that was waiting.
            loan.approval_log = append_log(loan.approval_log, current_user, "edited", "Replaced the change waiting for approval.")
            loan.pending_changes = None
        if loan.status in UNAPPROVED:
            loan.status = "ACTIVE"
            loan.approval_log = append_log(loan.approval_log, current_user, "approved", "Edited and approved by a superadmin.")
        db.commit()
        db.refresh(loan)
        return {**_one(db, loan), "message": "Loan updated."}

    if loan.status in UNAPPROVED:
        # Not approved yet: fix it and send it (again) from the first head.
        _log(db, loan, current_user, "edited", changed, "Sent (again) for approval.")
        _apply(loan, payload)
        loan.status = "PENDING"
        who = _route(db, loan, current_user, "edited", keep_log=True)
        _notify(db, _turn_ids(db, loan), f"{_actor(current_user)} updated {_loan_label(db, loan)} -- waiting for your approval.", loan)
        db.commit()
        db.refresh(loan)
        return {**_one(db, loan), "message": f"Loan updated and sent to {who} for approval."}

    # An approved loan: the edit applies right away and goes into the
    # loan's history (no approval; only a new loan needs one).
    if not changed:
        raise HTTPException(status_code=400, detail="Nothing was changed.")
    _log(db, loan, current_user, "edited", changed,
         "Replaced the change that was waiting for approval." if loan.pending_changes else None)
    _apply(loan, payload)
    if loan.pending_changes:
        loan.pending_changes = None
        loan.approval_log = append_log(loan.approval_log, current_user, "edited", "Replaced the change waiting for approval.")
        _clear_notices(db, loan.id)
    db.commit()
    db.refresh(loan)
    return {**_one(db, loan), "message": "Loan updated. The change is in the loan's history."}


class StatusIn(BaseModel):
    status: str  # ACTIVE | CANCELLED


@router.post("/{loan_id}/status")
def set_status(
    loan_id: int,
    payload: StatusIn,
    db: Session = Depends(get_db),
    current_user: User = Depends(_require_view),
):
    """Cancel (stop deducting, e.g. paid off outside payroll) or reopen."""
    _ensure_can_edit(db, current_user)
    if payload.status not in ("ACTIVE", "CANCELLED"):
        raise HTTPException(status_code=400, detail="Unknown status.")
    loan = _get(db, loan_id)
    if loan.status in UNAPPROVED:
        raise HTTPException(status_code=400, detail="This loan isn't approved yet.")
    if loan.status != payload.status:
        _log(db, loan, current_user, "cancelled" if payload.status == "CANCELLED" else "reopened")
    loan.status = payload.status
    db.commit()
    return _one(db, loan)


@router.delete("/{loan_id}")
def delete_loan(
    loan_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(_require_view),
):
    """Only a loan payroll never deducted (entered by mistake)."""
    _ensure_can_edit(db, current_user)
    loan = _get(db, loan_id)
    if db.query(EmployeeLoanPayment.id).filter(EmployeeLoanPayment.loan_id == loan.id).first():
        raise HTTPException(status_code=400, detail="Payroll already deducted this loan. Cancel it instead.")
    _ensure_month_open(db, loan)
    _clear_notices(db, loan.id)
    db.delete(loan)
    db.commit()
    return {"deleted": loan_id}


@router.get("/{loan_id}/payments")
def loan_payments(
    loan_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(_require_view),
):
    loan = _get(db, loan_id)
    payments = (
        db.query(EmployeeLoanPayment)
        .filter(EmployeeLoanPayment.loan_id == loan.id)
        .order_by(EmployeeLoanPayment.created_at.asc(), EmployeeLoanPayment.id.asc())
        .all()
    )
    users = {
        u.id: u.username
        for u in db.query(User).filter(User.id.in_({p.recorded_by for p in payments if p.recorded_by} or {0}))
    }
    return {
        "loan": _one(db, loan),
        "payments": [
            {
                "id": p.id,
                "amount": float(p.amount),
                "cutoff_period": p.cutoff_period,
                "note": p.note,
                "recorded_by": users.get(p.recorded_by),
                "created_at": p.created_at.isoformat() if p.created_at else None,
            }
            for p in payments
        ],
    }


class PaymentIn(BaseModel):
    amount: float = Field(gt=0)
    note: str | None = None


@router.post("/{loan_id}/payments")
def add_payment(
    loan_id: int,
    payload: PaymentIn,
    db: Session = Depends(get_db),
    current_user: User = Depends(_require_view),
):
    """A payment made outside payroll (e.g. paid at the SSS branch)."""
    _ensure_can_edit(db, current_user)
    loan = _get(db, loan_id)
    if loan.status in UNAPPROVED:
        raise HTTPException(status_code=400, detail="This loan isn't approved yet.")
    row = _one(db, loan)
    if payload.amount > row["balance"] + 0.005:
        raise HTTPException(status_code=400, detail=f"Only ₱{row['balance']:,.2f} is left on this loan.")
    db.add(EmployeeLoanPayment(
        loan_id=loan.id, amount=_money(payload.amount), cutoff_period=None,
        note=(payload.note or "").strip()[:200] or "Paid outside payroll", recorded_by=current_user.id,
    ))
    _log(db, loan, current_user, "payment",
         [{"label": "Paid outside payroll", "from": None, "to": f"₱{float(payload.amount):,.2f}"}],
         (payload.note or "").strip()[:300] or None)
    db.commit()
    return _one(db, loan)


# =========================
# APPROVAL (Org Chart)
# =========================
FIELD_LABELS = {
    "employee_id": "Employee",
    "loan_type": "Loan type",
    "reference_no": "Reference no.",
    "loan_amount": "Loan amount",
    "monthly_amortization": "Monthly amortization",
    "terms_months": "Terms (months)",
    "start_date": "First deduction month",
    "deduct_schedule": "When deducted",
    "opening_paid": "Already paid",
    "notes": "Notes",
}
SCHEDULE_LABELS = {"SPLIT": "Split", "FIRST": "15th", "SECOND": "Month end"}
TYPE_LABELS = {"SSS": "SSS", "PAGIBIG": "Pag-IBIG"}

# History (tpc_employee_loan_logs): what the page shows for each action.
LOG_LABELS = {
    "added": "Added",
    "edited": "Edited",
    "change_requested": "Change requested",
    "approved_step": "Approved (passed on)",
    "approved": "Approved",
    "change_approved": "Change approved and applied",
    "rejected": "Rejected",
    "change_rejected": "Change rejected",
    "change_withdrawn": "Change withdrawn",
    "cancelled": "Cancelled",
    "reopened": "Reopened",
    "payment": "Payment recorded",
    "documents_added": "Documents added",
    "document_removed": "Document removed",
}


def _log(db: Session, loan: EmployeeLoan | None, user: User, action: str, changes=None, note: str | None = None):
    if loan is None:
        return
    db.add(EmployeeLoanLog(
        loan_id=loan.id, action=action, changes=json.dumps(changes) if changes else None,
        note=(note or "").strip()[:300] or None, user_id=user.id if user else None,
    ))


def _snapshot(db: Session, payload: "LoanIn") -> list[dict]:
    """A new loan's values, as history lines (nothing -> value)."""
    data = _payload_json(payload)
    return [
        {"label": label, "from": None, "to": _show(db, field, data.get(field))}
        for field, label in FIELD_LABELS.items()
        if data.get(field) not in (None, "") and not (field == "opening_paid" and not data.get(field))
    ]


@router.get("/{loan_id}/history")
def loan_history(
    loan_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(_require_view),
):
    loan = _get(db, loan_id)
    rows = (
        db.query(EmployeeLoanLog)
        .filter(EmployeeLoanLog.loan_id == loan.id)
        .order_by(EmployeeLoanLog.created_at.desc(), EmployeeLoanLog.id.desc())
        .all()
    )
    users = {u.id: u for u in db.query(User).filter(User.id.in_({r.user_id for r in rows if r.user_id} or {0}))}
    return [
        {
            "id": r.id,
            "action": r.action,
            "label": LOG_LABELS.get(r.action, r.action),
            "changes": json.loads(r.changes) if r.changes else [],
            "note": r.note,
            "by": (display_name(users[r.user_id]) or users[r.user_id].username) if r.user_id in users else None,
            "at": utc_to_ph(r.created_at).strftime("%b %d, %Y %I:%M %p") if r.created_at else None,
        }
        for r in rows
    ]


def _is_superadmin(user: User) -> bool:
    role = user.role.value if hasattr(user.role, "value") else user.role
    return role == "superadmin"


def _actor(user: User) -> str:
    return display_name(user) or user.username


def _loan_label(db: Session, loan: EmployeeLoan) -> str:
    return f"the {TYPE_LABELS.get(loan.loan_type, loan.loan_type)} loan of {_name(db.get(Employee, loan.employee_id))}"


def _chain(loan: EmployeeLoan) -> list[int]:
    return [int(i) for i in load_json_list(loan.approval_chain)]


def _awaiting(loan: EmployeeLoan) -> bool:
    return loan.status == "PENDING" or bool(loan.pending_changes)


def _check_fixed_fields(db: Session, loan: EmployeeLoan, payload: LoanIn):
    has_payments = db.query(EmployeeLoanPayment.id).filter(EmployeeLoanPayment.loan_id == loan.id).first()
    if has_payments and (payload.employee_id != loan.employee_id or payload.loan_type != loan.loan_type):
        raise HTTPException(
            status_code=400,
            detail="Payroll already deducted this loan; the employee and loan type can't change.",
        )


def _payload_json(payload: LoanIn) -> dict:
    data = payload.model_dump(mode="json")
    data["start_date"] = payload.start_date.replace(day=1).isoformat()
    data["reference_no"] = (payload.reference_no or "").strip()[:60] or None
    data["notes"] = (payload.notes or "").strip()[:300] or None
    for key in ("loan_amount", "monthly_amortization", "opening_paid"):
        data[key] = round(float(data[key] or 0), 2)
    return data


def _show(db: Session, field: str, value) -> str:
    if value in (None, ""):
        return "—"
    if field == "employee_id":
        return _name(db.get(Employee, int(value)))
    if field == "loan_type":
        return TYPE_LABELS.get(value, value)
    if field == "deduct_schedule":
        return SCHEDULE_LABELS.get(value, value)
    if field in ("loan_amount", "monthly_amortization", "opening_paid"):
        return f"₱{float(value):,.2f}"
    if field == "start_date":
        return date.fromisoformat(str(value)[:10]).strftime("%b %Y")
    return str(value)


def _diff(db: Session, loan: EmployeeLoan, changes: dict) -> list[dict]:
    current = {
        "employee_id": loan.employee_id,
        "loan_type": loan.loan_type,
        "reference_no": loan.reference_no,
        "loan_amount": round(float(loan.loan_amount or 0), 2),
        "monthly_amortization": round(float(loan.monthly_amortization or 0), 2),
        "terms_months": loan.terms_months,
        "start_date": loan.start_date.isoformat() if loan.start_date else None,
        "deduct_schedule": loan.deduct_schedule,
        "opening_paid": round(float(loan.opening_paid or 0), 2),
        "notes": loan.notes,
    }
    out = []
    for field, label in FIELD_LABELS.items():
        if field in changes and (changes[field] or None) != (current[field] or None):
            out.append({
                "field": field,
                "label": label,
                "from": _show(db, field, current[field]),
                "to": _show(db, field, changes[field]),
            })
    return out


def _superadmin_ids(db: Session) -> list[int]:
    return [
        u.id
        for u in db.query(User).filter(User.is_active.is_(True)).all()
        if _is_superadmin(u)
    ]


def _turn_ids(db: Session, loan: EmployeeLoan) -> list[int]:
    """Who the loan waits on now: the head whose turn it is (skipping one
    who's out today), or the superadmins when no head is set up."""
    chain = _chain(loan)
    if not chain:
        return _superadmin_ids(db)
    index, _ = effective_step(db, chain, loan.approval_step)
    return [chain[index]]


def _route(db: Session, loan: EmployeeLoan, user: User, action: str, keep_log: bool = False) -> str:
    """Starts the approval from the encoder's unit; returns who it went to."""
    chain = resolve_chain(db, user.employee, user, KIND)
    loan.approval_chain = dump_chain(chain)
    loan.approval_step = 0
    loan.approval_requested_by = user.id
    loan.approval_log = append_log(loan.approval_log if keep_log else None, user, action)
    _clear_notices(db, loan.id)
    if not chain:
        return "a superadmin (no head has Loan Amortization ticked on the Org Chart)"
    first = db.get(User, _turn_ids(db, loan)[0])
    return f"{display_name(first) if first else 'the head'} (Org Chart)"


def _notify(db: Session, user_ids, message: str, loan: EmployeeLoan):
    for uid in dict.fromkeys(i for i in user_ids if i):
        db.add(Notification(
            type=NOTICE_TYPE,
            ref_id=loan.id,
            recipient_user_id=uid,
            message=message[:255],
            status="PENDING",
            created_at=datetime.utcnow(),
        ))


def _clear_notices(db: Session, loan_id: int, user_id: int | None = None):
    """Marks the approval notices on this loan as handled (everyone's, or
    one person's)."""
    q = db.query(Notification).filter(
        Notification.type == NOTICE_TYPE,
        Notification.ref_id == loan_id,
        Notification.status == "PENDING",
        Notification.message.like("%waiting for your approval%"),
    )
    if user_id is not None:
        q = q.filter(Notification.recipient_user_id == user_id)
    for n in q.all():
        n.status = "ACKNOWLEDGED"
        n.reviewed_at = datetime.utcnow()


def _can_decide(db: Session, user: User, loan: EmployeeLoan) -> bool:
    if not _awaiting(loan):
        return False
    if _is_superadmin(user):
        return True
    chain = _chain(loan)
    if not chain:
        return False
    acting, _ = acting_index(db, chain, loan.approval_step, user.id)
    return acting is not None


def _can_view_module(db: Session, user: User) -> bool:
    try:
        _require_view(request=None, current_user=user, db=db)
        return True
    except HTTPException:
        return False


def _approval_rows(db: Session, user: User, loans: list[EmployeeLoan]) -> list[dict]:
    rows = {r["id"]: r for r in _rows(db, loans)}
    users = {
        u.id: u
        for u in db.query(User).filter(
            User.id.in_({l.approval_requested_by for l in loans if l.approval_requested_by} or {0})
        )
    }
    out = []
    for loan in loans:
        changes = json.loads(loan.pending_changes) if loan.pending_changes else None
        requester = users.get(loan.approval_requested_by)
        done = loan.status == "REJECTED"
        chain_info = describe_chain(db, loan.approval_chain, loan.approval_step, loan.approval_log, done)
        waiting_on = None
        if not done and not _chain(loan):
            waiting_on = "A superadmin (no head has Loan Amortization ticked on the Org Chart)"
        out.append({
            **rows[loan.id],
            "request": "change" if changes else "new",
            "changes": _diff(db, loan, changes) if changes else [],
            "requested_by": display_name(requester) if requester else None,
            "requested_by_id": loan.approval_requested_by,
            "waiting_on": waiting_on,
            **chain_info,
            "can_decide": _can_decide(db, user, loan),
            "can_withdraw": not done and (
                loan.approval_requested_by == user.id or _is_superadmin(user)
            ),
        })
    return out


@router.get("/approvals")
def loan_approvals(
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Loans (and changes to loans) waiting for approval, plus new loans
    that were turned down. People with the Loan Amortization page see all
    of them; an Org Chart head without it sees the ones waiting on them."""
    loans = (
        db.query(EmployeeLoan)
        .filter(
            (EmployeeLoan.status.in_(UNAPPROVED)) | (EmployeeLoan.pending_changes.isnot(None))
        )
        .order_by(EmployeeLoan.updated_at.asc(), EmployeeLoan.id.asc())
        .all()
    )
    if not _can_view_module(db, current_user):
        loans = [l for l in loans if _can_decide(db, current_user, l)]
    return _approval_rows(db, current_user, loans)


def _get_awaiting(db: Session, loan_id: int) -> EmployeeLoan:
    loan = _get(db, loan_id)
    if not _awaiting(loan):
        raise HTTPException(status_code=400, detail="This loan isn't waiting for approval.")
    return loan


@router.post("/{loan_id}/approve")
def approve_loan(
    loan_id: int,
    note: str | None = Body(None, embed=True),
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """The head whose turn it is approves; the last one makes the loan
    (or its change) take effect. A superadmin can approve at any step."""
    loan = _get_awaiting(db, loan_id)
    if not _can_decide(db, current_user, loan):
        raise HTTPException(status_code=403, detail="It isn't your turn to approve this loan.")
    note = (note or "").strip()[:300] or None
    label = _loan_label(db, loan)
    is_change = bool(loan.pending_changes)
    chain = _chain(loan)
    _clear_notices(db, loan.id, current_user.id)

    if chain:
        acting, skipped = acting_index(db, chain, loan.approval_step, current_user.id)
        loan.approval_log = log_skipped(db, loan.approval_log, chain, skipped)
        loan.approval_log = append_log(loan.approval_log, current_user, "approved", note)
        if acting is not None and acting < len(chain) - 1:
            loan.approval_step = acting + 1
            _log(db, loan, current_user, "approved_step",
                 _diff(db, loan, json.loads(loan.pending_changes)) if is_change else None,
                 " ".join(x for x in (f"Step {acting + 1} of {len(chain)}{' (a change)' if is_change else ''}.", note or "") if x))
            _clear_notices(db, loan.id)
            _notify(db, _turn_ids(db, loan), f"{_actor(current_user)} approved {label}{' (a change)' if is_change else ''} -- waiting for your approval.", loan)
            db.commit()
            nxt = db.get(User, chain[acting + 1])
            return {"message": f"Approved -- passed to {display_name(nxt) if nxt else 'the next head'}."}
        if acting is not None:
            loan.approval_step = acting
    else:
        loan.approval_log = append_log(loan.approval_log, current_user, "approved", note)

    if is_change:
        changes = json.loads(loan.pending_changes)
        payload = LoanIn(**changes)
        _validate(payload)
        _check_fixed_fields(db, loan, payload)
        _log(db, loan, current_user, "change_approved", _diff(db, loan, changes), note)
        _apply(loan, payload)
        loan.pending_changes = None
        message = "Change approved and applied to the loan."
    else:
        _log(db, loan, current_user, "approved", None, note)
        loan.status = "ACTIVE"
        message = "Loan approved. Payroll starts deducting it from the start month."
    _clear_notices(db, loan.id)
    _notify(
        db,
        [loan.approval_requested_by] if loan.approval_requested_by != current_user.id else [],
        f"{_actor(current_user)} approved {label}{' (your change)' if is_change else ''}."
        + ("" if is_change else " Payroll deducts it from the start month."),
        loan,
    )
    db.commit()
    return {"message": message}


@router.post("/{loan_id}/reject")
def reject_loan(
    loan_id: int,
    note: str = Body(..., embed=True),
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    loan = _get_awaiting(db, loan_id)
    if not _can_decide(db, current_user, loan):
        raise HTTPException(status_code=403, detail="It isn't your turn to decide this loan.")
    note = (note or "").strip()
    if not note:
        raise HTTPException(status_code=400, detail="Enter why it's rejected.")
    chain = _chain(loan)
    if chain:
        _, skipped = acting_index(db, chain, loan.approval_step, current_user.id)
        loan.approval_log = log_skipped(db, loan.approval_log, chain, skipped)
    loan.approval_log = append_log(loan.approval_log, current_user, "rejected", note[:300])
    label = _loan_label(db, loan)
    is_change = bool(loan.pending_changes)
    if is_change:
        _log(db, loan, current_user, "change_rejected", _diff(db, loan, json.loads(loan.pending_changes)), note[:300])
        loan.pending_changes = None
        message = "Change rejected. The loan keeps its current values."
    else:
        _log(db, loan, current_user, "rejected", None, note[:300])
        loan.status = "REJECTED"
        message = "Loan rejected. Payroll won't deduct it."
    _clear_notices(db, loan.id)
    _notify(
        db,
        [loan.approval_requested_by] if loan.approval_requested_by != current_user.id else [],
        f"{_actor(current_user)} rejected {label}{' (your change)' if is_change else ''}: {note}",
        loan,
    )
    db.commit()
    return {"message": message}


@router.post("/{loan_id}/withdraw")
def withdraw_change(
    loan_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """The encoder (or a superadmin) takes back a change waiting for
    approval. A new loan waiting for approval is deleted instead."""
    loan = _get(db, loan_id)
    if not loan.pending_changes:
        raise HTTPException(status_code=400, detail="No change is waiting on this loan.")
    if loan.approval_requested_by != current_user.id and not _is_superadmin(current_user):
        raise HTTPException(status_code=403, detail="Only who made the change can withdraw it.")
    _log(db, loan, current_user, "change_withdrawn", _diff(db, loan, json.loads(loan.pending_changes)))
    loan.pending_changes = None
    loan.approval_log = append_log(loan.approval_log, current_user, "withdrawn")
    _clear_notices(db, loan.id)
    db.commit()
    return {"message": "Change withdrawn. The loan keeps its current values."}


# Bell: notices for me (a loan waiting on me, or mine approved / rejected).
@router.get("/alerts")
def loan_alerts(
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    notices = (
        db.query(Notification)
        .filter(
            Notification.type == NOTICE_TYPE,
            Notification.recipient_user_id == current_user.id,
            Notification.status == "PENDING",
        )
        .order_by(Notification.created_at.desc())
        .limit(100)
        .all()
    )
    return [
        {
            "id": n.id,
            "message": n.message,
            "loan_id": n.ref_id,
            "created_at": utc_to_ph(n.created_at).strftime("%b %d, %Y %I:%M %p") if n.created_at else None,
        }
        for n in notices
    ]


@router.post("/alerts/{notification_id}/acknowledge")
def acknowledge_loan_alert(
    notification_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    notice = (
        db.query(Notification)
        .filter(
            Notification.id == notification_id,
            Notification.type == NOTICE_TYPE,
            Notification.recipient_user_id == current_user.id,
        )
        .first()
    )
    if not notice:
        raise HTTPException(status_code=404, detail="Notice not found.")
    notice.status = "ACKNOWLEDGED"
    notice.reviewed_by_admin_id = current_user.id
    notice.reviewed_at = datetime.utcnow()
    db.commit()
    return {"message": "Acknowledged."}


# =========================
# DOCUMENTS
# =========================
def _doc_row(f: File, users: dict) -> dict:
    url = f.file_url or ""
    ext = url.rsplit(".", 1)[-1].lower() if "." in url.rsplit("/", 1)[-1] else ""
    return {
        "id": f.id,
        "file_url": url,
        "extension": ext,
        "uploaded_by": users.get(f.uploaded_by),
        "created_at": f.created_at.isoformat() if f.created_at else None,
    }


def _documents(db: Session, loan_id: int) -> list[dict]:
    files = (
        db.query(File)
        .filter(File.entity_type == DOC_ENTITY, File.entity_id == loan_id)
        .order_by(File.id.asc())
        .all()
    )
    users = {
        u.id: u.username
        for u in db.query(User).filter(User.id.in_({f.uploaded_by for f in files if f.uploaded_by} or {0}))
    }
    return [_doc_row(f, users) for f in files]


@router.get("/{loan_id}/documents")
def loan_documents(
    loan_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(_require_view),
):
    _get(db, loan_id)
    return _documents(db, loan_id)


@router.post("/{loan_id}/documents")
def upload_loan_documents(
    loan_id: int,
    files: list[UploadFile] = UploadField(...),
    db: Session = Depends(get_db),
    current_user: User = Depends(_require_view),
):
    """Attach files (PDF, photo, Word, Excel; up to 10 MB each, 10 at a
    time) to a loan."""
    from app.services.file_service import FileService

    _ensure_can_edit(db, current_user)
    loan = _get(db, loan_id)
    if not files:
        raise HTTPException(status_code=400, detail="Pick a file to upload.")
    if len(files) > DOC_MAX_FILES:
        raise HTTPException(status_code=400, detail=f"Upload up to {DOC_MAX_FILES} files at a time.")
    for f in files:
        name = f.filename or ""
        ext = name.rsplit(".", 1)[-1].lower() if "." in name else ""
        if ext not in DOC_EXTENSIONS:
            raise HTTPException(
                status_code=400,
                detail=f"{name} isn't allowed. Use PDF, a photo, Word or Excel.",
            )
        f.file.seek(0, 2)
        size = f.file.tell()
        f.file.seek(0)
        if size > DOC_MAX_BYTES:
            raise HTTPException(status_code=400, detail=f"{name} is over 10 MB.")
    _log(db, loan, current_user, "documents_added", None, ", ".join(f.filename or "file" for f in files)[:300])
    service = FileService()
    for f in files:
        url = service.upload(f, f"loans/{loan.id}")
        db.add(File(
            entity_type=DOC_ENTITY, entity_id=loan.id, document_type=DOC_TYPE,
            file_url=url, uploaded_by=current_user.id,
        ))
    db.commit()
    return _documents(db, loan.id)


@router.delete("/{loan_id}/documents/{file_id}")
def delete_loan_document(
    loan_id: int,
    file_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(_require_view),
):
    """Removes the file from the loan (the stored file itself is kept)."""
    _ensure_can_edit(db, current_user)
    _get(db, loan_id)
    f = (
        db.query(File)
        .filter(File.id == file_id, File.entity_type == DOC_ENTITY, File.entity_id == loan_id)
        .first()
    )
    if not f:
        raise HTTPException(status_code=404, detail="Document not found.")
    _log(db, db.get(EmployeeLoan, loan_id), current_user, "document_removed", None,
         (f.file_url or "").rsplit("/", 1)[-1][:300] or None)
    db.delete(f)
    db.commit()
    return _documents(db, loan_id)
