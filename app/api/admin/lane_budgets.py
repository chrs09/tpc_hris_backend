"""Trip Management -> Lane Budgets: the preset trip budget per lane.
See app/services/lane_budgets.py for how it's used.

View: superadmin, coordinator admin, or Lane Budgets ticked on the Org
Chart (e.g. Accounting). Edit: superadmin, coordinator admin, or an
editable Lane Budgets tick. Tolerance: superadmin."""

import json
from datetime import date

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy import func
from sqlalchemy.orm import Session, joinedload

from app.core.database import get_db
from app.core.dependencies import has_editable_grant, require_role_or_module
from app.models.customer import Customer, CustomerTier
from app.models.stores import Store
from app.models.trip_lane_budget import TripBudgetSnapshot, TripLaneBudget
from app.models.truck_type import TruckType
from app.models.user import User
from app.services import lane_budgets as LB

router = APIRouter(prefix="/admin/lane-budgets", tags=["Lane Budgets"])

MODULE = "trip_management.lane_budgets"
EDIT_ROLES = ("superadmin", "coordinator_admin")
_require_view = require_role_or_module(roles=list(EDIT_ROLES), module_key=MODULE)


def _role(user) -> str:
    return getattr(user.role, "value", user.role) or ""


def _can_edit(db: Session, user: User) -> bool:
    return _role(user) in EDIT_ROLES or has_editable_grant(db, user, [MODULE])


def _ensure_edit(db: Session, user: User):
    if not _can_edit(db, user):
        raise HTTPException(status_code=403, detail="You can view lane budgets but not change them.")


def _query(db: Session):
    return db.query(TripLaneBudget).options(
        joinedload(TripLaneBudget.truck_type),
        joinedload(TripLaneBudget.customer_tier).joinedload(CustomerTier.customer),
        joinedload(TripLaneBudget.origin_store),
        joinedload(TripLaneBudget.destination_store),
    )


def _serialize(row: TripLaneBudget, used: int = 0) -> dict:
    lines = LB.load_lines(row.lines)
    tier = row.customer_tier
    return {
        "id": row.id,
        "name": row.name,
        "lane": LB.describe(row),
        "truck_type_id": row.truck_type_id,
        "truck_type": row.truck_type.name if row.truck_type else None,
        "customer_tier_id": row.customer_tier_id,
        "customer_tier": (
            f"{tier.customer.name} · {tier.name}" if tier and tier.customer else (tier.name if tier else None)
        ),
        "origin_store_id": row.origin_store_id,
        "origin": row.origin_store.name if row.origin_store else None,
        "destination_area": row.destination_area,
        "destination_store_id": row.destination_store_id,
        "destination_store": row.destination_store.name if row.destination_store else None,
        "fuel_liters": float(row.fuel_liters) if row.fuel_liters is not None else None,
        "lines": lines,
        "total": float(LB.lines_total(lines)),
        "effective_from": row.effective_from.isoformat() if row.effective_from else None,
        "is_active": bool(row.is_active),
        "notes": row.notes,
        "trips_using": used,
    }


@router.get("")
def list_lane_budgets(
    db: Session = Depends(get_db),
    current_user: User = Depends(_require_view),
):
    used = dict(
        db.query(TripBudgetSnapshot.lane_budget_id, func.count(TripBudgetSnapshot.id))
        .group_by(TripBudgetSnapshot.lane_budget_id)
        .all()
    )
    rows = _query(db).order_by(TripLaneBudget.is_active.desc(), TripLaneBudget.id.desc()).all()
    return {
        "rows": [_serialize(r, used.get(r.id, 0)) for r in rows],
        "can_edit": _can_edit(db, current_user),
        "can_set_tolerance": _role(current_user) == "superadmin",
        "tolerance_pct": float(LB.tolerance(db)),
        "categories": [{"value": k, "label": v} for k, v in LB.CATEGORIES.items()],
    }


@router.get("/options")
def lane_budget_options(
    db: Session = Depends(get_db),
    current_user: User = Depends(_require_view),
):
    """Pickers: truck types, customer tiers, origins (hubs), areas."""
    tiers = (
        db.query(CustomerTier)
        .options(joinedload(CustomerTier.customer))
        .filter(CustomerTier.is_active.is_(True))
        .all()
    )
    areas = sorted(
        {a.strip() for (a,) in db.query(Store.area).filter(Store.area.isnot(None)).distinct() if a and a.strip()},
        key=str.lower,
    )
    return {
        "truck_types": [{"id": t.id, "name": t.name} for t in db.query(TruckType).order_by(TruckType.name)],
        "tiers": sorted(
            (
                {"id": t.id, "name": f"{t.customer.name} · {t.name}" if t.customer else t.name}
                for t in tiers
            ),
            key=lambda t: t["name"].lower(),
        ),
        "origins": [
            {"id": s.id, "name": s.name}
            for s in db.query(Store).filter(Store.is_hub.is_(True)).order_by(Store.name)
        ],
        "areas": areas,
    }


@router.get("/stores")
def search_destination_stores(
    q: str = "",
    db: Session = Depends(get_db),
    current_user: User = Depends(_require_view),
):
    term = (q or "").strip()
    if len(term) < 2:
        return []
    rows = (
        db.query(Store)
        .filter(Store.name.ilike(f"%{term}%"))
        .order_by(Store.name)
        .limit(20)
        .all()
    )
    return [{"id": s.id, "name": s.name, "area": s.area} for s in rows]


class LaneBudgetIn(BaseModel):
    name: str | None = None
    truck_type_id: int | None = None
    customer_tier_id: int | None = None
    origin_store_id: int | None = None
    destination_area: str | None = None
    destination_store_id: int | None = None
    fuel_liters: float | None = None
    lines: list[dict] = []
    effective_from: date
    is_active: bool = True
    notes: str | None = None


def _apply(row: TripLaneBudget, payload: LaneBudgetIn):
    if not (payload.origin_store_id or (payload.destination_area or "").strip() or payload.destination_store_id):
        raise HTTPException(status_code=400, detail="Set the lane: an origin, a destination area or a location.")
    try:
        lines = LB.clean_lines(payload.lines)
    except ValueError as error:
        raise HTTPException(status_code=400, detail=str(error))
    if not lines:
        raise HTTPException(status_code=400, detail="Add at least one budget line.")
    if payload.fuel_liters is not None and not (0 <= payload.fuel_liters <= 1000):
        raise HTTPException(status_code=400, detail="Fuel liters must be from 0 to 1,000.")
    row.name = (payload.name or "").strip()[:150] or None
    row.truck_type_id = payload.truck_type_id
    row.customer_tier_id = payload.customer_tier_id
    row.origin_store_id = payload.origin_store_id
    row.destination_area = (payload.destination_area or "").strip()[:100] or None
    row.destination_store_id = payload.destination_store_id
    row.fuel_liters = payload.fuel_liters
    row.lines = json.dumps(lines)
    row.effective_from = payload.effective_from
    row.is_active = payload.is_active
    row.notes = (payload.notes or "").strip()[:2000] or None


@router.post("")
def create_lane_budget(
    payload: LaneBudgetIn,
    db: Session = Depends(get_db),
    current_user: User = Depends(_require_view),
):
    _ensure_edit(db, current_user)
    row = TripLaneBudget(created_by=current_user.id, updated_by=current_user.id)
    _apply(row, payload)
    db.add(row)
    db.commit()
    return _serialize(_query(db).filter(TripLaneBudget.id == row.id).first())


@router.put("/{row_id}")
def update_lane_budget(
    row_id: int,
    payload: LaneBudgetIn,
    db: Session = Depends(get_db),
    current_user: User = Depends(_require_view),
):
    """Trips already dispatched keep their snapshot."""
    _ensure_edit(db, current_user)
    row = db.get(TripLaneBudget, row_id)
    if not row:
        raise HTTPException(status_code=404, detail="Lane budget not found.")
    _apply(row, payload)
    row.updated_by = current_user.id
    db.commit()
    return _serialize(_query(db).filter(TripLaneBudget.id == row.id).first())


@router.delete("/{row_id}")
def delete_lane_budget(
    row_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(_require_view),
):
    """Removed when no trip used it; otherwise turned off (trips keep
    their snapshot either way)."""
    _ensure_edit(db, current_user)
    row = db.get(TripLaneBudget, row_id)
    if not row:
        raise HTTPException(status_code=404, detail="Lane budget not found.")
    used = db.query(TripBudgetSnapshot).filter(TripBudgetSnapshot.lane_budget_id == row.id).count()
    if used:
        row.is_active = False
        row.updated_by = current_user.id
        db.commit()
        return {"message": f"Turned off. {used} trip(s) used it and keep their budget."}
    db.delete(row)
    db.commit()
    return {"message": "Lane budget removed."}


class ToleranceIn(BaseModel):
    tolerance_pct: float


@router.put("/settings/tolerance")
def save_tolerance(
    payload: ToleranceIn,
    db: Session = Depends(get_db),
    current_user: User = Depends(_require_view),
):
    if _role(current_user) != "superadmin":
        raise HTTPException(status_code=403, detail="Only superadmin can change the tolerance.")
    try:
        value = LB.save_tolerance(db, payload.tolerance_pct)
    except ValueError as error:
        raise HTTPException(status_code=400, detail=str(error))
    db.commit()
    return {"tolerance_pct": float(value)}
