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
    # One or more succeeding categories get the same amounts.
    next_profile_ids: list[int] = []
    next_profile_id: int | None = None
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
    """The same amounts, from the same date, for every category picked --
    all saved or none."""
    first = db.get(TripRateProfile, payload.first_profile_id)
    if not first:
        raise HTTPException(status_code=404, detail="Category not found.")
    ids = list(dict.fromkeys(payload.next_profile_ids + ([payload.next_profile_id] if payload.next_profile_id else [])))
    if not ids:
        raise HTTPException(status_code=400, detail="Pick at least one succeeding trip category.")
    if first.id in ids:
        raise HTTPException(
            status_code=400,
            detail=f"Leave out {first.profile_name} -- its own next rate already applies.",
        )
    nexts = db.query(TripRateProfile).filter(TripRateProfile.id.in_(ids)).all()
    if len(nexts) != len(ids):
        raise HTTPException(status_code=404, detail="Category not found.")
    values = {p: getattr(payload, p) for p in PARTS}
    if all(v is None for v in values.values()):
        raise HTTPException(status_code=400, detail="Fill at least one rate.")
    if any(v is not None and v < 0 for v in values.values()):
        raise HTTPException(status_code=400, detail="Rates can't be negative.")
    _guard_locked(db, payload.effective_from, "added")
    taken = [
        n.profile_name
        for n in nexts
        if db.query(TripCarryRate.id)
        .filter(
            TripCarryRate.first_profile_id == first.id,
            TripCarryRate.next_profile_id == n.id,
            TripCarryRate.effective_from == payload.effective_from,
        )
        .first()
    ]
    if taken:
        raise HTTPException(
            status_code=400,
            detail=f"{', '.join(taken)} already {'has' if len(taken) == 1 else 'have'} a rate from that date. Remove it first, or pick another date.",
        )
    rows = []
    for n in nexts:
        row = TripCarryRate(
            first_profile_id=first.id,
            next_profile_id=n.id,
            effective_from=payload.effective_from,
            notes=(payload.notes or "").strip() or None,
            created_by_user_id=current_user.id,
            **values,
        )
        db.add(row)
        rows.append(row)
    db.commit()
    for row in rows:
        db.refresh(row)
    return {"message": "Saved.", "rows": [_row(r) for r in rows]}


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
