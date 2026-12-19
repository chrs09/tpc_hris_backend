"""Driver / helper rates by trip category, truck type and lane, each
with an effective date (Trip Management -> Trip Category & Rates ->
Driver Rates). How a trip picks its rate: app/services/trip_rates.py."""

import json
from datetime import date, datetime

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy.orm import Session, joinedload

from app.core.database import get_db
from app.core.dependencies import require_role_or_module
from app.models.stores import Store
from app.models.TripRate import TripRateProfile
from app.models.trip_rate_rule import TripRateRule
from app.models.trip_rate_rule_history import TripRateRuleHistory
from app.models.truck_type import TruckType
from app.models.user import User
from app.services.payroll_lock import latest_locked_end
from app.services.trip_rates import RATE_FIELDS

router = APIRouter(prefix="/trip-rate-rules", tags=["Trip Rate Rules"])

_require_rates = require_role_or_module(
    roles=["coordinator_admin"],
    # Customer rates are set from Customer Chart, so its editors too.
    module_key=["trip_management.trip_categories", "customers.customers"],
)


def _num(value):
    return float(value) if value is not None else None


def _serialize(rule: TripRateRule) -> dict:
    return {
        "id": rule.id,
        "trip_rate_profile_id": rule.trip_rate_profile_id,
        "trip_rate_profile": rule.trip_rate_profile.profile_name if rule.trip_rate_profile else None,
        "truck_type_id": rule.truck_type_id,
        "truck_type": rule.truck_type.name if rule.truck_type else None,
        "origin_store_id": rule.origin_store_id,
        "origin_store": rule.origin_store.name if rule.origin_store else None,
        "destination_area": rule.destination_area,
        "destination_store_id": rule.destination_store_id,
        "destination_store": rule.destination_store.name if rule.destination_store else None,
        "customer_id": rule.customer_id,
        "customer": rule.customer.name if rule.customer else None,
        **{field: _num(getattr(rule, field)) for field in RATE_FIELDS},
        "effective_from": rule.effective_from.isoformat(),
        "notes": rule.notes,
    }


@router.get("")
def list_rate_rules(
    # A customer's own rates (Customer Chart -> Rates); without it, the
    # Driver Rates lanes (no customer).
    customer_id: int | None = None,
    db: Session = Depends(get_db),
    current_user: User = Depends(_require_rates),
):
    rules = (
        db.query(TripRateRule)
        .options(
            joinedload(TripRateRule.trip_rate_profile),
            joinedload(TripRateRule.truck_type),
            joinedload(TripRateRule.origin_store),
            joinedload(TripRateRule.destination_store),
            joinedload(TripRateRule.customer),
        )
        .filter(
            TripRateRule.customer_id == customer_id
            if customer_id
            else TripRateRule.customer_id.is_(None)
        )
        .order_by(TripRateRule.effective_from.desc(), TripRateRule.id.desc())
        .all()
    )
    areas = sorted(
        {a for (a,) in db.query(Store.area).filter(Store.area.isnot(None)).distinct() if a}
    )
    locked_until = latest_locked_end(db)
    return {
        "rules": [_serialize(r) for r in rules],
        "options": {
            "categories": [
                {"id": p.id, "name": p.profile_name, "is_active": p.is_active}
                for p in db.query(TripRateProfile).order_by(TripRateProfile.profile_name).all()
            ],
            "truck_types": [
                {"id": t.id, "name": t.name}
                for t in db.query(TruckType).filter(TruckType.is_active.is_(True)).order_by(TruckType.name).all()
            ],
            # From: any location -- hubs, then suppliers, then customers.
            "origins": [
                {"id": s.id, "name": s.name, "is_hub": s.is_hub, "is_supplier": s.is_supplier}
                for s in db.query(Store)
                .order_by(Store.is_hub.desc(), Store.is_supplier.desc(), Store.name)
                .all()
            ],
            # To: any outlet -- customers, suppliers and hubs (e.g. a
            # wingvan trip Consolacion -> Cebu Plant).
            "destinations": [
                {
                    "id": s.id,
                    "name": s.name,
                    "area": s.area,
                    "is_supplier": s.is_supplier,
                    "is_hub": s.is_hub,
                }
                for s in db.query(Store)
                .order_by(Store.is_hub.desc(), Store.name)
                .all()
            ],
            "areas": areas,
        },
        # Rates in effect up to this date are part of locked payroll.
        "locked_until": locked_until.isoformat() if locked_until else None,
    }


class RuleIn(BaseModel):
    trip_rate_profile_id: int | None = None
    truck_type_id: int | None = None
    origin_store_id: int | None = None
    destination_area: str | None = None
    destination_store_id: int | None = None
    customer_id: int | None = None
    driver_first_trip_rate: float | None = None
    driver_allowance: float | None = None
    driver_other: float | None = None
    driver_next_trip_rate: float | None = None
    helper_first_trip_rate: float | None = None
    helper_next_trip_rate: float | None = None
    driver_next_other: float | None = None
    helper_first_other: float | None = None
    helper_next_other: float | None = None
    one_helper_first_trip_rate: float | None = None
    one_helper_first_other: float | None = None
    one_helper_next_trip_rate: float | None = None
    one_helper_next_other: float | None = None
    one_helper_driver_first_trip_rate: float | None = None
    one_helper_driver_allowance: float | None = None
    one_helper_driver_other: float | None = None
    one_helper_driver_next_trip_rate: float | None = None
    one_helper_driver_next_other: float | None = None
    effective_from: date
    notes: str | None = None


LANE_KEYS = (
    "trip_rate_profile_id",
    "truck_type_id",
    "origin_store_id",
    "destination_area",
    "destination_store_id",
    "customer_id",
)


def _lane_text(rule: TripRateRule) -> tuple:
    """(category, truck, from, to) as names; "Any" when blank. A customer
    rate's "from" is its customer."""
    if rule.customer_id:
        return (
            rule.trip_rate_profile.profile_name if rule.trip_rate_profile else "Any",
            rule.truck_type.name if rule.truck_type else "Any",
            f"Customer: {rule.customer.name}" if rule.customer else "Customer",
            "Any",
        )
    return (
        rule.trip_rate_profile.profile_name if rule.trip_rate_profile else "Any",
        rule.truck_type.name if rule.truck_type else "Any",
        rule.origin_store.name if rule.origin_store else "Any",
        rule.destination_store.name
        if rule.destination_store
        else (f"Area: {rule.destination_area}" if rule.destination_area else "Any"),
    )


def _values(rule: TripRateRule) -> dict:
    """What the history compares: lane names, every rate, date, notes."""
    category, truck, origin, dest = _lane_text(rule)
    return {
        "category": category,
        "truck": truck,
        "from": origin,
        "to": dest,
        **{field: _num(getattr(rule, field)) for field in RATE_FIELDS},
        "effective_from": rule.effective_from.isoformat() if rule.effective_from else None,
        "notes": rule.notes,
    }


def _record(db: Session, rule: TripRateRule, action: str, before: dict | None, user: User):
    """Write one history row. Nothing is written for a save that changed nothing."""
    after = _values(rule) if action != "deleted" else None
    keys = (after or before or {}).keys()
    changes = {
        k: [(before or {}).get(k), (after or {}).get(k)]
        for k in keys
        if (before or {}).get(k) != (after or {}).get(k)
    }
    if not changes:
        return
    category, truck, origin, dest = _lane_text(rule)
    db.add(
        TripRateRuleHistory(
            rule_id=rule.id,
            action=action,
            **{k: getattr(rule, k) for k in LANE_KEYS},
            label=f"{category} · {truck} · {origin} → {dest}"[:500],
            changes=json.dumps(changes, default=str),
            user_id=user.id,
            username=user.username,
            created_at=datetime.utcnow(),
        )
    )


def _guard_locked(db: Session, effective_from: date, verb: str):
    locked_until = latest_locked_end(db)
    if locked_until and effective_from <= locked_until:
        raise HTTPException(
            status_code=409,
            detail=(
                f"Payroll is locked up to {locked_until:%b %d, %Y}, so a rate in effect "
                f"on or before then can't be {verb}. Add a new rate with a later "
                "effective date instead."
            ),
        )


def _apply(db: Session, rule: TripRateRule, payload: RuleIn):
    area = (payload.destination_area or "").strip() or None
    rates = {field: getattr(payload, field) for field in RATE_FIELDS}
    if all(v is None for v in rates.values()):
        raise HTTPException(status_code=400, detail="Enter at least one rate.")
    if any(v is not None and v < 0 for v in rates.values()):
        raise HTTPException(status_code=400, detail="Rates can't be negative.")

    duplicate = (
        db.query(TripRateRule)
        .filter(
            TripRateRule.trip_rate_profile_id == payload.trip_rate_profile_id,
            TripRateRule.truck_type_id == payload.truck_type_id,
            TripRateRule.origin_store_id == payload.origin_store_id,
            TripRateRule.destination_area == area,
            TripRateRule.destination_store_id == payload.destination_store_id,
            TripRateRule.customer_id == payload.customer_id,
            TripRateRule.effective_from == payload.effective_from,
            TripRateRule.id != (rule.id or 0),
        )
        .first()
    )
    if duplicate:
        raise HTTPException(
            status_code=400,
            detail="A rate for the same category, truck, lane and effective date already exists.",
        )

    if payload.customer_id:
        from app.models.customer import Customer

        if not db.get(Customer, payload.customer_id):
            raise HTTPException(status_code=400, detail="Customer not found.")
        if payload.driver_first_trip_rate is None:
            raise HTTPException(status_code=400, detail="A customer rate needs a Driver 1st rate.")
        # A customer rate is by category / truck only (no lane).
        payload.origin_store_id = payload.destination_store_id = None
        payload.destination_area = None
        area = None
        # Its parts blank = 0 (not the category's), so the rate typed is
        # what the trip pays.
        for basic, parts in (
            ("driver_first_trip_rate", ("driver_allowance", "driver_other")),
            ("driver_next_trip_rate", ("driver_next_other",)),
            ("helper_first_trip_rate", ("helper_first_other",)),
            ("helper_next_trip_rate", ("helper_next_other",)),
        ):
            if rates.get(basic) is not None:
                for part in parts:
                    if rates.get(part) is None:
                        rates[part] = 0.0
    rule.customer_id = payload.customer_id or None
    rule.trip_rate_profile_id = payload.trip_rate_profile_id
    rule.truck_type_id = payload.truck_type_id
    rule.origin_store_id = payload.origin_store_id
    # An exact outlet replaces the area.
    rule.destination_store_id = payload.destination_store_id or None
    rule.destination_area = None if rule.destination_store_id else area
    for field, value in rates.items():
        setattr(rule, field, value)
    rule.effective_from = payload.effective_from
    rule.notes = (payload.notes or "").strip() or None


@router.post("")
def create_rate_rule(
    payload: RuleIn,
    db: Session = Depends(get_db),
    current_user: User = Depends(_require_rates),
):
    _guard_locked(db, payload.effective_from, "added")
    rule = TripRateRule(created_by=current_user.id)
    _apply(db, rule, payload)
    db.add(rule)
    db.flush()
    db.refresh(rule)
    _record(db, rule, "added", None, current_user)
    db.commit()
    db.refresh(rule)
    return _serialize(rule)


def _get(db: Session, rule_id: int) -> TripRateRule:
    rule = db.query(TripRateRule).filter(TripRateRule.id == rule_id).first()
    if not rule:
        raise HTTPException(status_code=404, detail="Rate not found.")
    return rule


@router.put("/{rule_id}")
def update_rate_rule(
    rule_id: int,
    payload: RuleIn,
    db: Session = Depends(get_db),
    current_user: User = Depends(_require_rates),
):
    rule = _get(db, rule_id)
    _guard_locked(db, rule.effective_from, "changed")
    _guard_locked(db, payload.effective_from, "changed")
    before = _values(rule)
    _apply(db, rule, payload)
    rule.updated_by = current_user.id
    rule.updated_at = datetime.utcnow()
    db.flush()
    # Reload the names (category, stores) for the new ids.
    db.expire(rule, ["trip_rate_profile", "truck_type", "origin_store", "destination_store", "customer"])
    _record(db, rule, "changed", before, current_user)
    db.commit()
    db.refresh(rule)
    return _serialize(rule)


@router.delete("/{rule_id}")
def delete_rate_rule(
    rule_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(_require_rates),
):
    rule = _get(db, rule_id)
    _guard_locked(db, rule.effective_from, "deleted")
    _record(db, rule, "deleted", _values(rule), current_user)
    db.delete(rule)
    db.commit()
    return {"message": "Rate deleted."}


@router.get("/history")
def rate_rule_history(
    rule_id: int | None = None,
    limit: int = 300,
    db: Session = Depends(get_db),
    current_user: User = Depends(_require_rates),
):
    """Newest first. With rule_id: every change on that rate's lane (same
    category, truck, from and to) -- including later rates added for it."""
    query = db.query(TripRateRuleHistory)
    if rule_id is not None:
        source = db.query(TripRateRule).filter(TripRateRule.id == rule_id).first() or (
            db.query(TripRateRuleHistory)
            .filter(TripRateRuleHistory.rule_id == rule_id)
            .order_by(TripRateRuleHistory.id.desc())
            .first()
        )
        if not source:
            return {"entries": []}
        for key in LANE_KEYS:
            value = getattr(source, key)
            column = getattr(TripRateRuleHistory, key)
            query = query.filter(column.is_(None) if value is None else column == value)
    rows = (
        query.order_by(TripRateRuleHistory.created_at.desc(), TripRateRuleHistory.id.desc())
        .limit(max(1, min(limit, 1000)))
        .all()
    )
    return {
        "entries": [
            {
                "id": r.id,
                "rule_id": r.rule_id,
                "action": r.action,
                "label": r.label,
                "changes": json.loads(r.changes) if r.changes else {},
                "username": r.username,
                # UTC; the page shows it in PH time.
                "created_at": r.created_at.isoformat() + "Z",
            }
            for r in rows
        ]
    }
