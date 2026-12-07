"""Reveal a full bank / ID number (logged), and the log of reveals.

Screens get bank and ID numbers masked (••••1234). People with the
"Reveal bank and ID numbers" tick (hris.reveal_ids; superadmin always),
and anyone for their own record, can reveal them here; every reveal is
saved to tpc_confidential_views (Administrator -> Confidential Views).
"""

from datetime import timedelta

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel
from sqlalchemy.orm import Session

from app.core.database import get_db
from app.core.dependencies import get_current_user, require_superadmin
from app.models.applicant_onboarding import ApplicantOnboarding
from app.models.applicants import Applicant
from app.models.confidential_view import ConfidentialView
from app.models.employee_bank import EmployeeBank
from app.models.employee_government import EmployeeGovernmentDetails
from app.models.employees import Employee
from app.models.user import User
from app.services import confidential

router = APIRouter(prefix="/confidential", tags=["Confidential data"])

PH = timedelta(hours=8)
WHAT = ("bank", "government")


class RevealIn(BaseModel):
    subject_type: str  # employee / applicant
    subject_id: int
    what: str  # bank / government
    source: str | None = None  # the page it's revealed on
    # One number only (e.g. "sss_number"); empty = the whole group.
    field: str | None = None


def _name(first, last) -> str:
    return " ".join(p for p in (first, last) if p)


@router.post("/reveal")
def reveal(
    payload: RevealIn,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    if payload.what not in WHAT:
        raise HTTPException(status_code=400, detail="Pick bank or government.")

    if payload.subject_type == "employee":
        employee = db.get(Employee, payload.subject_id)
        if employee is None:
            raise HTTPException(status_code=404, detail="Employee not found.")
        own = confidential.is_self(current_user, employee.id)
        name = _name(employee.first_name, employee.last_name)
        if payload.what == "bank":
            row = db.query(EmployeeBank).filter_by(employee_id=employee.id).first()
            fields = confidential.BANK_FIELDS
        else:
            row = db.query(EmployeeGovernmentDetails).filter_by(employee_id=employee.id).first()
            fields = confidential.GOVERNMENT_FIELDS
    elif payload.subject_type == "applicant":
        applicant = db.get(Applicant, payload.subject_id)
        if applicant is None:
            raise HTTPException(status_code=404, detail="Applicant not found.")
        own = False
        name = _name(applicant.first_name, applicant.last_name)
        row = db.query(ApplicantOnboarding).filter_by(applicant_id=applicant.id).first()
        fields = (
            ("account_name", "account_number")
            if payload.what == "bank"
            else ("sss", "philhealth", "pagibig", "tin")
        )
    else:
        raise HTTPException(status_code=400, detail="Pick employee or applicant.")

    if not own and not confidential.has_access(db, current_user, confidential.REVEAL_IDS):
        raise HTTPException(
            status_code=403,
            detail="You don't have access to reveal bank and ID numbers.",
        )

    if payload.field:
        if payload.field not in fields:
            raise HTTPException(status_code=400, detail="Unknown field.")
        fields = (payload.field,)
    values = {f: (getattr(row, f) if row else None) for f in fields}
    if not own:
        # The log names the single number when one was revealed.
        confidential.log_reveal(
            db, current_user, payload.subject_type, payload.subject_id, name,
            payload.field or payload.what, payload.source,
        )
    return {"values": values}


@router.get("/views")
def list_views(
    subject_type: str | None = Query(None),
    subject_id: int | None = Query(None),
    user_id: int | None = Query(None),
    limit: int = Query(500, ge=1, le=2000),
    db: Session = Depends(get_db),
    current_user: User = Depends(require_superadmin),
):
    """Every reveal, newest first (superadmin)."""
    query = db.query(ConfidentialView)
    if subject_type:
        query = query.filter(ConfidentialView.subject_type == subject_type)
    if subject_id:
        query = query.filter(ConfidentialView.subject_id == subject_id)
    if user_id:
        query = query.filter(ConfidentialView.user_id == user_id)
    rows = query.order_by(ConfidentialView.viewed_at.desc(), ConfidentialView.id.desc()).limit(limit)
    return [
        {
            "id": r.id,
            "viewed_at": (r.viewed_at + PH).isoformat(timespec="seconds"),
            "user_id": r.user_id,
            "user_name": r.user_name,
            "subject_type": r.subject_type,
            "subject_id": r.subject_id,
            "subject_name": r.subject_name,
            "what": r.what,
            "source": r.source,
        }
        for r in rows
    ]
