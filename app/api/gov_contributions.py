# app/api/gov_contributions.py
#
# HRIS -> Government Contributions: every employee with their SSS /
# PhilHealth / Pag-IBIG / TIN numbers (same fields as Employee Details ->
# Government & Legal) and which contributions payroll deducts for them.
# Payroll (PayrollList.jsx) reads the ticks from the employee list
# (`contributions`); unticked = not deducted.

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel
from sqlalchemy.orm import Session

from app.core.database import get_db
from app.core.dependencies import get_current_user, require_role_or_module
from app.models.employee_government import EmployeeGovernmentDetails
from app.models.employees import Employee
from app.models.gov_number_change import GovNumberChange
from app.models.user import User
from app.services import confidential, gov_number_log

router = APIRouter(prefix="/government-contributions", tags=["Government Contributions"])

_require_view = require_role_or_module(roles=["admin"], module_key="hris.government_contributions")

FLAGS = ("has_sss", "has_philhealth", "has_pagibig", "has_tax")
NUMBERS = ("sss_number", "philhealth_number", "pagibig_number", "tin_number")


def _row(emp: Employee, gov: EmployeeGovernmentDetails | None, encoded: dict | None = None) -> dict:
    return {
        # Latest change per number: {field: {by, at}} -- "who encoded it".
        "encoded": encoded or {},
        "employee_id": emp.id,
        "name": f"{emp.last_name}, {emp.first_name}" + (f" {emp.suffix}" if emp.suffix else ""),
        "department": emp.department,
        "position": emp.position,
        "payroll_type": emp.payroll_type,
        "is_active": bool(emp.is_active),
        # Masked (••••1234); Reveal shows them (app/services/confidential.py).
        **{n: (confidential.mask(getattr(gov, n)) if gov else None) for n in NUMBERS},
        **{f: bool(getattr(gov, f)) if gov else False for f in FLAGS},
    }


def _gov_for(db: Session, employee_id: int) -> EmployeeGovernmentDetails:
    gov = (
        db.query(EmployeeGovernmentDetails)
        .filter(EmployeeGovernmentDetails.employee_id == employee_id)
        .first()
    )
    if gov is None:
        gov = EmployeeGovernmentDetails(employee_id=employee_id)
        db.add(gov)
    return gov


@router.get("")
def list_contributions(
    include_inactive: bool = Query(False),
    db: Session = Depends(get_db),
    current_user: User = Depends(_require_view),
):
    query = db.query(Employee)
    if not include_inactive:
        query = query.filter(Employee.is_active == 1)
    employees = query.order_by(Employee.department, Employee.last_name, Employee.first_name).all()
    ids = [e.id for e in employees]
    govs = {
        g.employee_id: g
        for g in (
            db.query(EmployeeGovernmentDetails)
            .filter(EmployeeGovernmentDetails.employee_id.in_(ids))
            .all()
            if ids
            else []
        )
    }
    encoded = _latest_changes(db, ids)
    return [_row(e, govs.get(e.id), encoded.get(e.id)) for e in employees]


def _latest_changes(db: Session, ids: list[int]) -> dict:
    """{employee_id: {field: {by, at}}} -- newest change of each number."""
    out: dict = {}
    if not ids:
        return out
    rows = (
        db.query(GovNumberChange)
        .filter(GovNumberChange.employee_id.in_(ids))
        .order_by(GovNumberChange.changed_at.desc(), GovNumberChange.id.desc())
        .all()
    )
    for c in rows:
        fields = out.setdefault(c.employee_id, {})
        if c.field not in fields:
            fields[c.field] = {"by": c.changed_by_name, "at": gov_number_log.fmt(c.changed_at)}
    return out


@router.get("/{employee_id}/history")
def number_history(
    employee_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(_require_view),
):
    """Every change of this employee's SSS / PhilHealth / Pag-IBIG / TIN."""
    rows = (
        db.query(GovNumberChange)
        .filter(GovNumberChange.employee_id == employee_id)
        .order_by(GovNumberChange.changed_at.desc(), GovNumberChange.id.desc())
        .all()
    )
    return [
        {
            **gov_number_log.payload(c),
            "old_value": confidential.mask(c.old_value),
            "new_value": confidential.mask(c.new_value),
        }
        for c in rows
    ]


def _digits(value) -> str:
    return "".join(ch for ch in str(value or "") if ch.isdigit())


@router.get("/search-numbers")
def search_numbers(
    q: str = Query(..., max_length=40),
    include_inactive: bool = Query(False),
    db: Session = Depends(get_db),
    current_user: User = Depends(_require_view),
):
    """Employees whose SSS / PhilHealth / Pag-IBIG / TIN contains these
    digits (at least 4). The numbers are encrypted, so this is done here
    rather than on the page; only the matching employee ids go back."""
    wanted = _digits(q)
    if len(wanted) < 4:
        return {"employee_ids": []}
    query = db.query(EmployeeGovernmentDetails).join(
        Employee, Employee.id == EmployeeGovernmentDetails.employee_id
    )
    if not include_inactive:
        query = query.filter(Employee.is_active == 1)
    ids = [
        g.employee_id
        for g in query.all()
        if any(wanted in _digits(getattr(g, n)) for n in NUMBERS)
    ]
    return {"employee_ids": ids}


class ContributionIn(BaseModel):
    sss_number: str | None = None
    philhealth_number: str | None = None
    pagibig_number: str | None = None
    tin_number: str | None = None
    has_sss: bool | None = None
    has_philhealth: bool | None = None
    has_pagibig: bool | None = None
    has_tax: bool | None = None


def _ensure_can_edit(db: Session, user: User):
    from app.core.dependencies import has_editable_grant

    role = user.role.value if hasattr(user.role, "value") else user.role
    if role in ("superadmin", "admin") or has_editable_grant(
        db, user, ["hris.government_contributions"]
    ):
        return
    raise HTTPException(status_code=403, detail="You can view this page but not edit it.")


def _apply(gov: EmployeeGovernmentDetails, payload: ContributionIn):
    data = payload.model_dump(exclude_unset=True)
    for n in NUMBERS:
        # A masked copy (••••1234) sent back unchanged: keep the number.
        if n in data and not confidential.is_masked(data[n]):
            gov_value = (data[n] or "").strip()[:50] or None
            setattr(gov, n, gov_value)
    for f in FLAGS:
        if f in data and data[f] is not None:
            setattr(gov, f, bool(data[f]))


@router.put("/{employee_id}")
def update_contribution(
    employee_id: int,
    payload: ContributionIn,
    db: Session = Depends(get_db),
    current_user: User = Depends(_require_view),
):
    _ensure_can_edit(db, current_user)
    emp = db.get(Employee, employee_id)
    if emp is None:
        raise HTTPException(status_code=404, detail="Employee not found.")
    gov = _gov_for(db, employee_id)
    before = gov_number_log.snapshot(gov)
    _apply(gov, payload)
    gov_number_log.record(db, employee_id, before, gov, current_user, "Government Contributions")
    db.commit()
    db.refresh(gov)
    return _row(emp, gov, _latest_changes(db, [employee_id]).get(employee_id))


class BulkIn(BaseModel):
    employee_ids: list[int]
    flag: str
    value: bool


@router.put("")
def bulk_update(
    payload: BulkIn,
    db: Session = Depends(get_db),
    current_user: User = Depends(_require_view),
):
    """Tick / untick one contribution for many employees (e.g. everyone
    shown on the page)."""
    _ensure_can_edit(db, current_user)
    if payload.flag not in FLAGS:
        raise HTTPException(status_code=400, detail="Unknown contribution.")
    ids = list(dict.fromkeys(payload.employee_ids))
    existing = {
        g.employee_id: g
        for g in db.query(EmployeeGovernmentDetails).filter(
            EmployeeGovernmentDetails.employee_id.in_(ids or [0])
        )
    }
    valid = {e_id for (e_id,) in db.query(Employee.id).filter(Employee.id.in_(ids or [0]))}
    for e_id in ids:
        if e_id not in valid:
            continue
        gov = existing.get(e_id)
        if gov is None:
            gov = EmployeeGovernmentDetails(employee_id=e_id)
            db.add(gov)
        setattr(gov, payload.flag, payload.value)
    db.commit()
    return {"updated": len(valid)}


# =========================================================
# SSS BASIS (what the SSS bracket is looked up from)
# =========================================================
# Per payroll type: "basic" = Base Pay (basic for the cutoff, no allowance /
# OT / holiday / others) or "gross" = Gross Pay. Payroll reads this.
SSS_BASIS_KEY = "sss_basis"
SSS_BASIS_TYPES = ("Monthly", "Daily", "Weekly")
SSS_BASIS_DEFAULT = {t: "basic" for t in SSS_BASIS_TYPES}


def sss_basis(db: Session) -> dict:
    import json

    from app.models.app_setting import AppSetting

    row = db.query(AppSetting).filter(AppSetting.key == SSS_BASIS_KEY).first()
    try:
        saved = json.loads(row.value) if row and row.value else {}
    except ValueError:
        saved = {}
    return {
        t: saved.get(t) if saved.get(t) in ("basic", "gross") else SSS_BASIS_DEFAULT[t]
        for t in SSS_BASIS_TYPES
    }


@router.get("/settings/sss-basis")
def get_sss_basis(
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    return sss_basis(db)


@router.put("/settings/sss-basis")
def set_sss_basis(
    payload: dict,
    db: Session = Depends(get_db),
    current_user: User = Depends(_require_view),
):
    import json

    from app.models.app_setting import AppSetting

    _ensure_can_edit(db, current_user)
    value = sss_basis(db)
    for t in SSS_BASIS_TYPES:
        if t in payload:
            if payload[t] not in ("basic", "gross"):
                raise HTTPException(status_code=400, detail="Pick Base Pay or Gross Pay.")
            value[t] = payload[t]
    row = db.query(AppSetting).filter(AppSetting.key == SSS_BASIS_KEY).first()
    if row is None:
        row = AppSetting(
            key=SSS_BASIS_KEY,
            value=json.dumps(value),
            description="SSS bracket basis per payroll type: basic (Base Pay) or gross (Gross Pay).",
        )
        db.add(row)
    else:
        row.value = json.dumps(value)
    db.commit()
    return value


# =========================================================
# PHILHEALTH (premium table)
# =========================================================
# Payroll works out PhilHealth from the Monthly Basic Salary (MBS):
#   Monthly-paid:          MBS = monthly basic
#   Daily / weekly-paid:   MBS = daily rate x factor (313) / 12
#   Per trip (drivers / helpers): MBS = minimum daily wage x factor / 12
# MBS is kept between the floor and ceiling; premium = MBS x rate, half
# employee / half employer. Employee share: half each semi-monthly cutoff,
# or all of it in the month's last week for weekly pay runs.
PHILHEALTH_KEY = "philhealth_settings"
PHILHEALTH_DEFAULT = {
    "rate": 5.0,
    "floor": 10000.0,
    "ceiling": 100000.0,
    "factor": 313,
    "min_wage": 582.0,
}


def philhealth_settings(db: Session) -> dict:
    import json

    from app.models.app_setting import AppSetting

    row = db.query(AppSetting).filter(AppSetting.key == PHILHEALTH_KEY).first()
    try:
        saved = json.loads(row.value) if row and row.value else {}
    except ValueError:
        saved = {}
    out = dict(PHILHEALTH_DEFAULT)
    for k in PHILHEALTH_DEFAULT:
        try:
            if saved.get(k) is not None:
                out[k] = float(saved[k])
        except (TypeError, ValueError):
            pass
    return out


@router.get("/settings/philhealth")
def get_philhealth_settings(
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    return philhealth_settings(db)


@router.put("/settings/philhealth")
def set_philhealth_settings(
    payload: dict,
    db: Session = Depends(get_db),
    current_user: User = Depends(_require_view),
):
    import json

    from app.models.app_setting import AppSetting

    _ensure_can_edit(db, current_user)
    value = philhealth_settings(db)
    for k in PHILHEALTH_DEFAULT:
        if k in payload:
            try:
                v = float(payload[k])
            except (TypeError, ValueError):
                raise HTTPException(status_code=400, detail="Enter numbers only.")
            if v <= 0:
                raise HTTPException(status_code=400, detail="Values must be more than 0.")
            value[k] = v
    if value["rate"] > 100:
        raise HTTPException(status_code=400, detail="The rate is a percent, e.g. 5.")
    if value["floor"] > value["ceiling"]:
        raise HTTPException(status_code=400, detail="The floor can't be more than the ceiling.")
    row = db.query(AppSetting).filter(AppSetting.key == PHILHEALTH_KEY).first()
    if row is None:
        row = AppSetting(
            key=PHILHEALTH_KEY,
            value=json.dumps(value),
            description="PhilHealth premium: rate %, MBS floor / ceiling, factor (313), minimum daily wage for per-trip.",
        )
        db.add(row)
    else:
        row.value = json.dumps(value)
    db.commit()
    return value
