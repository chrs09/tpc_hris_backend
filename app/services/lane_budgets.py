"""Lane budgets: the preset trip budget of a lane (Trip Management ->
Lane Budgets), copied onto a trip at dispatch as its snapshot.

- Ops / dispatch keep one row per lane (truck type, customer tier,
  origin -> destination area or location) with the usual fuel liters and
  budget lines (fuel, tolls, meals, parking, shipping ...). Accounting
  reviews it.
- Dispatch copies the matching row onto the trip (TripBudgetSnapshot).
  Later edits to the table don't change trips already dispatched.
- Trip Expenses -> trip budget: a request within the snapshot total plus
  the tolerance (AppSetting trip_budget_tolerance_pct, default 5%) goes
  straight to Finance; above it, or with no lane budget, a reason is
  required and the Org Chart heads approve. No lane budget = flagged so
  the lane can be added.
- Fuel requests show the lane's usual fuel liters to the issuer.
- At liquidation the snapshot is the budget-vs-actual baseline.
"""

import json
from datetime import date, datetime
from decimal import ROUND_HALF_UP, Decimal

from sqlalchemy.orm import Session, joinedload

from app.models.app_setting import AppSetting
from app.models.trip_lane_budget import TripBudgetSnapshot, TripLaneBudget
from app.utils.timezone import utc_to_ph

TOLERANCE_KEY = "trip_budget_tolerance_pct"
DEFAULT_TOLERANCE = Decimal("5")
CENT = Decimal("0.01")

# Trip Expenses categories a lane budget line can use.
CATEGORIES = {
    "fuel": "Fuel",
    "toll": "Toll",
    "food": "Meals",
    "parking": "Parking",
    "shipping": "Shipping / vessel",
    "port": "Port fees",
    "lodging": "Lodging",
    "other": "Other",
}

_WEIGHTS = {
    "truck_type_id": 2,
    "customer_tier_id": 3,
    "origin_store_id": 4,
    "destination_area": 4,
    "destination_store_id": 6,
}


def _norm(value):
    return (value or "").strip().lower() or None


def money(value) -> Decimal:
    try:
        return Decimal(str(value or 0)).quantize(CENT, rounding=ROUND_HALF_UP)
    except Exception:
        return Decimal("0")


def load_lines(raw) -> list[dict]:
    try:
        rows = json.loads(raw or "[]")
    except (TypeError, ValueError):
        return []
    return [
        {
            "category": r.get("category"),
            "category_label": CATEGORIES.get(r.get("category"), r.get("category")),
            "description": r.get("description"),
            "amount": float(money(r.get("amount"))),
        }
        for r in rows
        if isinstance(r, dict)
    ]


def clean_lines(lines: list) -> list[dict]:
    out = []
    for i, raw in enumerate(lines or [], start=1):
        category = (raw.get("category") or "").strip().lower()
        if category not in CATEGORIES:
            raise ValueError(f"Line {i}: pick a category.")
        amount = money(raw.get("amount"))
        if amount < 0:
            raise ValueError(f"Line {i}: the amount can't be negative.")
        out.append({
            "category": category,
            "description": (raw.get("description") or "").strip()[:200] or None,
            "amount": str(amount),
        })
    return out


def lines_total(lines: list[dict]) -> Decimal:
    return sum((money(l.get("amount")) for l in lines), Decimal("0"))


def describe(row: TripLaneBudget) -> str:
    parts = []
    if row.truck_type:
        parts.append(row.truck_type.name)
    tier = row.customer_tier
    if tier:
        customer = getattr(tier.customer, "name", None)
        parts.append(f"{customer} {tier.name}" if customer else tier.name)
    origin = row.origin_store.name if row.origin_store else "Any origin"
    to = row.destination_store.name if row.destination_store else (row.destination_area or "Any destination")
    parts.append(f"{origin} → {to}")
    return " · ".join(parts)


def trip_facts(trip) -> dict:
    vehicle = getattr(trip, "vehicle_unit", None)
    destination = getattr(trip, "destination_store", None)
    return {
        "truck_type_id": vehicle.truck_type_id if vehicle else None,
        "customer_tier_id": getattr(trip, "customer_tier_id", None),
        "origin_store_id": trip.origin_store_id,
        "destination_area": _norm(destination.area) if destination else None,
        "destination_store_id": trip.destination_store_id,
    }


def _score(row: TripLaneBudget, facts: dict, on: date | None) -> int | None:
    if not row.is_active:
        return None
    if on is not None and row.effective_from and row.effective_from > on:
        return None
    score = 0
    for field, weight in _WEIGHTS.items():
        wanted = getattr(row, field)
        if field == "destination_area":
            wanted = _norm(wanted)
        if wanted is None:
            continue
        if facts.get(field) != wanted:
            return None
        score += weight
    return score


def trip_day(trip) -> date:
    when = trip.start_time or trip.created_at
    return utc_to_ph(when).date() if when else utc_to_ph(datetime.utcnow()).date()


def match(db: Session, trip, on: date | None = None) -> TripLaneBudget | None:
    """The most specific active lane budget for the trip on its date."""
    facts = trip_facts(trip)
    on = on or trip_day(trip)
    rows = (
        db.query(TripLaneBudget)
        .options(
            joinedload(TripLaneBudget.truck_type),
            joinedload(TripLaneBudget.customer_tier),
            joinedload(TripLaneBudget.origin_store),
            joinedload(TripLaneBudget.destination_store),
        )
        .filter(TripLaneBudget.is_active.is_(True))
        .all()
    )
    ranked = sorted(
        (
            (score, row)
            for row in rows
            # A lane: at least an origin or a destination.
            if (row.origin_store_id or row.destination_area or row.destination_store_id)
            and (score := _score(row, facts, on)) is not None
        ),
        key=lambda pair: (pair[0], pair[1].effective_from, pair[1].id),
        reverse=True,
    )
    return ranked[0][1] if ranked else None


def snapshot_for(db: Session, trip, create: bool = True) -> TripBudgetSnapshot | None:
    """The trip's snapshot; made from its lane budget the first time
    (dispatch, or later for trips dispatched before lane budgets). None
    when the trip's lane has no budget. Flushes, doesn't commit."""
    if trip is None:
        return None
    snap = db.query(TripBudgetSnapshot).filter(TripBudgetSnapshot.trip_id == trip.id).first()
    if snap is not None or not create:
        return snap
    row = match(db, trip)
    if row is None:
        return None
    lines = json.loads(row.lines or "[]")
    snap = TripBudgetSnapshot(
        trip_id=trip.id,
        lane_budget_id=row.id,
        lane_label=(row.name or describe(row))[:300],
        fuel_liters=row.fuel_liters,
        lines=json.dumps(lines),
        total=lines_total(lines),
    )
    db.add(snap)
    db.flush()
    return snap


def tolerance(db: Session) -> Decimal:
    row = db.query(AppSetting).filter(AppSetting.key == TOLERANCE_KEY).first()
    try:
        return Decimal(row.value) if row else DEFAULT_TOLERANCE
    except Exception:
        return DEFAULT_TOLERANCE


def save_tolerance(db: Session, pct) -> Decimal:
    value = money(pct)
    if value < 0 or value > 100:
        raise ValueError("Use a tolerance from 0 to 100%.")
    row = db.query(AppSetting).filter(AppSetting.key == TOLERANCE_KEY).first()
    if row is None:
        row = AppSetting(
            key=TOLERANCE_KEY,
            value=str(value),
            description="Trip budget: % above the lane budget allowed without Org Chart approval.",
        )
        db.add(row)
    else:
        row.value = str(value)
    return value


def limit(db: Session, total: Decimal) -> Decimal:
    """Most a trip budget request can be without approval."""
    return (money(total) * (1 + tolerance(db) / 100)).quantize(CENT, rounding=ROUND_HALF_UP)


def snapshot_dict(db: Session, snap: TripBudgetSnapshot | None) -> dict | None:
    if snap is None:
        return None
    return {
        "lane_budget_id": snap.lane_budget_id,
        "lane": snap.lane_label,
        "fuel_liters": float(snap.fuel_liters) if snap.fuel_liters is not None else None,
        "lines": load_lines(snap.lines),
        "total": float(snap.total or 0),
        "tolerance_pct": float(tolerance(db)),
        "max_without_approval": float(limit(db, snap.total or 0)),
    }


def fuel_amount(snap: TripBudgetSnapshot | None) -> float | None:
    if snap is None:
        return None
    amounts = [l["amount"] for l in load_lines(snap.lines) if l["category"] == "fuel"]
    return float(sum(amounts)) if amounts else None
