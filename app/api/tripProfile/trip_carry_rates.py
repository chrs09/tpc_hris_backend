# app/api/tripProfile/trip_carry_rates.py
#
# Trip Categories -> a "carry next rate" category (e.g. KA) -> Succeeding
# trip rates: what a DP / KD / PUP... trip pays when it follows a KA first
# trip that day. Dated like the other rates; locked payroll days can't
# change. Model: app/models/trip_carry_rate.py.

from datetime import date

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel
from sqlalchemy.orm import Session, joinedload

from app.core.database import get_db
from app.models.TripRate import TripRateProfile
from app.models.trip_carry_rate import TripCarryRate
from app.models.user import User
from app.services.payroll_lock import latest_locked_end
from app.utils.user_display import display_name

from app.api.tripProfile.trip_rate_rules import _guard_locked, _require_rates

router = APIRouter(prefix="/trip-carry-rates", tags=["Trip Carry Rates"])

PARTS = ("driver_next_basic", "driver_next_other", "helper_next_basic", "helper_next_other")


def _num(value):
    return None if value is None else float(value)


def _row(r: TripCarryRate) -> dict:
    return {
        "id": r.id,
        "first_profile_id": r.first_profile_id,
        "next_profile_id": r.next_profile_id,
        "next_profile_name": r.next_profile.profile_name if r.next_profile else None,
        "effective_from": r.effective_from.isoformat(),
        **{p: _num(getattr(r, p)) for p in PARTS},
        "notes": r.notes,
        "created_by": display_name(r.created_by) if r.created_by else None,
        "created_at": r.created_at.isoformat() + "Z" if r.created_at else None,
    }


@router.get("")
def list_carry_rates(
    first_profile_id: int = Query(...),
    db: Session = Depends(get_db),
    current_user: User = Depends(_require_rates),
):
    rows = (
        db.query(TripCarryRate)
        .options(joinedload(TripCarryRate.next_profile), joinedload(TripCarryRate.created_by))
        .filter(TripCarryRate.first_profile_id == first_profile_id)
        .order_by(TripCarryRate.effective_from.asc(), TripCarryRate.id.asc())
        .all()
    )
    locked = latest_locked_end(db)
    return {
        "rows": [_row(r) for r in rows],
        "locked_until": locked.isoformat() if locked else None,
    }


class CarryRateIn(BaseModel):
    first_profile_id: int
    next_profile_id: int
    effective_from: date
    driver_next_basic: float | None = None
    driver_next_other: float | None = None
    helper_next_basic: float | None = None
    helper_next_other: float | None = None
    notes: str | None = None


@router.post("")
def add_carry_rate(
    payload: CarryRateIn,
    db: Session = Depends(get_db),
    current_user: User = Depends(_require_rates),
):
    first = db.get(TripRateProfile, payload.first_profile_id)
    nxt = db.get(TripRateProfile, payload.next_profile_id)
    if not first or not nxt:
        raise HTTPException(status_code=404, detail="Category not found.")
    if first.id == nxt.id:
        raise HTTPException(status_code=400, detail="Pick another category -- its own next rate already applies.")
    values = {p: getattr(payload, p) for p in PARTS}
    if all(v is None for v in values.values()):
        raise HTTPException(status_code=400, detail="Fill at least one rate.")
    if any(v is not None and v < 0 for v in values.values()):
        raise HTTPException(status_code=400, detail="Rates can't be negative.")
    _guard_locked(db, payload.effective_from, "added")
    same_day = (
        db.query(TripCarryRate)
        .filter(
            TripCarryRate.first_profile_id == first.id,
            TripCarryRate.next_profile_id == nxt.id,
            TripCarryRate.effective_from == payload.effective_from,
        )
        .first()
    )
    if same_day:
        raise HTTPException(
            status_code=400,
            detail=f"{nxt.profile_name} already has a rate from that date. Remove it first, or pick another date.",
        )
    row = TripCarryRate(
        first_profile_id=first.id,
        next_profile_id=nxt.id,
        effective_from=payload.effective_from,
        notes=(payload.notes or "").strip() or None,
        created_by_user_id=current_user.id,
        **values,
    )
    db.add(row)
    db.commit()
    db.refresh(row)
    return {"message": "Saved.", "row": _row(row)}


@router.delete("/{row_id}")
def delete_carry_rate(
    row_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(_require_rates),
):
    row = db.get(TripCarryRate, row_id)
    if not row:
        raise HTTPException(status_code=404, detail="Not found.")
    _guard_locked(db, row.effective_from, "removed")
    db.delete(row)
    db.commit()
    return {"message": "Removed."}
