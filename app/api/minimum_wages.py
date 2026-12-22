"""Administrator -> Minimum Wage: minimum daily wage by effective date.

Read by any signed-in user (payroll uses it for PhilHealth of per-trip
drivers / helpers: the wage on or before the cutoff's end x 313 / 12).
Changes: superadmin or the "administrator.minimum_wage" Org Chart tick."""

from datetime import date

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy.orm import Session

from app.core.database import get_db
from app.core.dependencies import get_current_user, require_role_or_module
from app.models.minimum_wage import MinimumWage
from app.models.user import User

router = APIRouter(prefix="/minimum-wages", tags=["minimum-wages"])

_require_write = require_role_or_module(roles=[], module_key="administrator.minimum_wage")


class WageIn(BaseModel):
    effective_date: date
    daily_wage: float
    area: str | None = None
    note: str | None = None


def _out(db: Session, w: MinimumWage) -> dict:
    by = db.get(User, w.updated_by_user_id or w.created_by_user_id) if (w.updated_by_user_id or w.created_by_user_id) else None
    return {
        "id": w.id,
        "effective_date": w.effective_date.isoformat(),
        "daily_wage": float(w.daily_wage),
        "area": w.area,
        "note": w.note,
        "updated_by": getattr(by, "username", None) or getattr(by, "email", None) if by else None,
        "updated_at": (w.updated_at or w.created_at).isoformat() if (w.updated_at or w.created_at) else None,
    }


def _check(db: Session, payload: WageIn, wage_id: int | None = None):
    if payload.daily_wage <= 0:
        raise HTTPException(status_code=400, detail="Enter a daily wage more than 0.")
    clash = db.query(MinimumWage).filter(MinimumWage.effective_date == payload.effective_date)
    if wage_id:
        clash = clash.filter(MinimumWage.id != wage_id)
    if clash.first():
        raise HTTPException(status_code=400, detail="There's already a wage starting on that date. Edit that one instead.")


@router.get("")
def list_minimum_wages(db: Session = Depends(get_db), current_user: User = Depends(get_current_user)):
    rows = db.query(MinimumWage).order_by(MinimumWage.effective_date.desc()).all()
    return [_out(db, w) for w in rows]


@router.post("", status_code=201)
def add_minimum_wage(payload: WageIn, db: Session = Depends(get_db), current_user: User = Depends(_require_write)):
    _check(db, payload)
    w = MinimumWage(
        effective_date=payload.effective_date,
        daily_wage=round(payload.daily_wage, 2),
        area=(payload.area or "").strip() or None,
        note=(payload.note or "").strip() or None,
        created_by_user_id=current_user.id,
    )
    db.add(w)
    db.commit()
    db.refresh(w)
    return _out(db, w)


@router.put("/{wage_id}")
def update_minimum_wage(
    wage_id: int, payload: WageIn, db: Session = Depends(get_db), current_user: User = Depends(_require_write)
):
    w = db.get(MinimumWage, wage_id)
    if not w:
        raise HTTPException(status_code=404, detail="Wage not found.")
    _check(db, payload, wage_id)
    w.effective_date = payload.effective_date
    w.daily_wage = round(payload.daily_wage, 2)
    w.area = (payload.area or "").strip() or None
    w.note = (payload.note or "").strip() or None
    w.updated_by_user_id = current_user.id
    db.commit()
    db.refresh(w)
    return _out(db, w)


@router.delete("/{wage_id}")
def delete_minimum_wage(wage_id: int, db: Session = Depends(get_db), current_user: User = Depends(_require_write)):
    w = db.get(MinimumWage, wage_id)
    if not w:
        raise HTTPException(status_code=404, detail="Wage not found.")
    db.delete(w)
    db.commit()
    return {"message": "Deleted."}
