"""Customer Chart rules for a trip (Trip Dispatch, Edit Assigned Trip,
Trip Manual Entries, rate preview).

A trip belongs to the customer and tier of its FIRST destination. A
location has a home tier and can also be in other tiers (Customer Chart
"Also add here"); the tier picked on Trip Dispatch decides which. The tier
decides the rate:

  rate_source "lane"          -- a Driver Rates lane rule (truck type +
                                 origin -> location). No lane rule: the
                                 location's trip profile. Neither: blocked.
  rate_source "trip_profile"  -- the location's trip profile (a more
                                 specific Driver Rates rule still
                                 overrides it, as before). No profile:
                                 a lane rule. Neither: blocked.

A location not on the chart yet ("Unassigned") works the same: its trip
profile, else a lane rule (hubs no longer have profiles). All destinations of one trip must be the same customer.
"""

import json
from datetime import date
from types import SimpleNamespace

from fastapi import HTTPException
from sqlalchemy.orm import Session

from app.models.customer import RATE_SOURCE_LANE, CustomerTier
from app.models.TripRate import TripRateProfile
from app.services.trip_rates import customer_rule_for, lane_rule_for, load_rules, resolve_trip_rates


def tier_truck_type_ids(tier: CustomerTier | None) -> list[int]:
    if not tier or not tier.truck_type_ids:
        return []
    try:
        return [int(x) for x in json.loads(tier.truck_type_ids)]
    except (TypeError, ValueError):
        return []


def tiers_of(store) -> list[CustomerTier]:
    """Home tier first, then the tiers it's also in."""
    out = [store.customer_tier] if store.customer_tier_id and store.customer_tier else []
    for link in getattr(store, "extra_tier_links", None) or []:
        if link.customer_tier and link.customer_tier.id not in {t.id for t in out}:
            out.append(link.customer_tier)
    return out


def tier_ids_of(store) -> list[int]:
    return [t.id for t in tiers_of(store)]


def _active_profile(db: Session, store) -> TripRateProfile | None:
    if not store.trip_rate_profile_id:
        return None
    return (
        db.query(TripRateProfile)
        .filter(
            TripRateProfile.id == store.trip_rate_profile_id,
            TripRateProfile.is_active.is_(True),
        )
        .first()
    )


def plan_trip(
    db: Session,
    destinations: list,
    origin,
    vehicle,
    on: date | None,
    rules=None,
    expected_tier_id: int | None = None,
    allow_no_rate: bool = False,
) -> SimpleNamespace:
    """-> SimpleNamespace(profile, tier, customer_id, lane_rule).
    Raises HTTPException(400) saying what to fix when the trip can't go.
    allow_no_rate: a special trip -- no category / lane rate is fine (the
    coordinator types its rate); the other checks still apply."""
    primary = destinations[0]
    tiers = tiers_of(primary)
    if expected_tier_id:
        # The tier picked on Trip Dispatch -- any tier the location is in.
        tier = next((t for t in tiers if t.id == int(expected_tier_id)), None)
        if tier is None:
            raise HTTPException(
                status_code=400,
                detail=f'"{primary.name}" isn\'t in the tier picked for this trip.',
            )
    else:
        tier = tiers[0] if tiers else None
        # In more than one tier: the one whose customer every stop shares.
        if len(tiers) > 1 and len(destinations) > 1:
            for candidate in tiers:
                if all(
                    any(t.customer_id == candidate.customer_id for t in tiers_of(s))
                    for s in destinations[1:]
                ):
                    tier = candidate
                    break
    if tier is not None and not tier.is_active:
        raise HTTPException(
            status_code=400,
            detail=f'"{primary.name}" is under tier {tier.name}, which is turned off on the Customer Chart.',
        )

    if tier is not None:
        for store in destinations[1:]:
            if not any(t.customer_id == tier.customer_id for t in tiers_of(store)):
                raise HTTPException(
                    status_code=400,
                    detail=(
                        f'"{store.name}" isn\'t under {tier.customer.name}. '
                        "All stops of one trip must be for the same customer."
                    ),
                )
        allowed = tier_truck_type_ids(tier)
        if allowed and (not vehicle or vehicle.truck_type_id not in allowed):
            raise HTTPException(
                status_code=400,
                detail=f"Tier {tier.name} of {tier.customer.name} doesn't allow this truck type.",
            )

    profile = _active_profile(db, primary)
    lane_rule = None
    # A customer rate (Customer Chart -> Rates) pays the trip on its own.
    rules = rules if rules is not None else load_rules(db)
    customer_rule = customer_rule_for(
        tier.customer_id if tier is not None else None,
        profile.id if profile else None,
        vehicle,
        on,
        rules,
    )
    if customer_rule is not None:
        allow_no_rate = True
    if tier is not None and tier.rate_source == RATE_SOURCE_LANE:
        rules = rules if rules is not None else load_rules(db)
        lane_rule = lane_rule_for(origin.id if origin else None, primary, vehicle, on, rules)
        if lane_rule is None and profile is None and not allow_no_rate:
            truck = vehicle.truck_type.name if vehicle and vehicle.truck_type else "this truck"
            origin_name = origin.name if origin else "the start point"
            raise HTTPException(
                status_code=400,
                detail=(
                    f"No lane rate for {truck} · {origin_name} → {primary.name}. "
                    "Add one in Trip Category & Rates → Driver Rates."
                ),
            )
    elif profile is None:
        # No trip profile (e.g. a hub -- hub profiles were removed): a
        # Driver Rates lane rate for this truck + start point -> location
        # pays it, same as T1 (Bacolod Plant -> Consolacion DC, 10wwv).
        rules = rules if rules is not None else load_rules(db)
        lane_rule = lane_rule_for(origin.id if origin else None, primary, vehicle, on, rules)
        if lane_rule is None and not allow_no_rate:
            truck = vehicle.truck_type.name if vehicle and vehicle.truck_type else "this truck"
            origin_name = origin.name if origin else "the start point"
            raise HTTPException(
                status_code=400,
                detail=(
                    f'"{primary.name}" has no active trip profile and there\'s no lane rate for '
                    f"{truck} · {origin_name} → {primary.name}. Add the lane in "
                    "Trip Category & Rates → Driver Rates."
                ),
            )

    return SimpleNamespace(
        profile=profile,
        tier=tier,
        customer_id=tier.customer_id if tier is not None else None,
        lane_rule=lane_rule,
        customer_rule=customer_rule,
    )


def apply_plan(trip, plan) -> None:
    """Writes the planned category / customer / tier onto a trip."""
    trip.trip_rate_profile_id = plan.profile.id if plan.profile else None
    trip.customer_id = plan.customer_id
    trip.customer_tier_id = plan.tier.id if plan.tier else None


def preview_rates(
    db: Session,
    destinations: list,
    origin,
    vehicle,
    on: date,
    helper_count: int = 0,
    tier_id: int | None = None,
    is_special: bool = False,
) -> dict:
    """What a trip would pay (driver / helper 1st & next) and why, without
    saving anything -- the line under Trip Dispatch."""
    rules = load_rules(db)
    plan = plan_trip(
        db, destinations, origin, vehicle, on, rules=rules, expected_tier_id=tier_id,
        allow_no_rate=is_special,
    )
    primary = destinations[0]
    draft = SimpleNamespace(
        trip_rate_profile=plan.profile,
        trip_rate_profile_id=plan.profile.id if plan.profile else None,
        vehicle_unit=vehicle,
        origin_store_id=origin.id if origin else None,
        destination_store=primary,
        destination_store_id=primary.id,
        customer_id=plan.customer_id,
        trip_helpers=[None] * helper_count,
    )
    rates = resolve_trip_rates(draft, on, rules)
    return {
        "customer": plan.tier.customer.name if plan.tier else None,
        "tier": plan.tier.name if plan.tier else None,
        "rate_source": plan.tier.rate_source if plan.tier else "trip_profile",
        "trip_category": plan.profile.profile_name if plan.profile else None,
        "driver_first_trip_rate": rates["driver_first_trip_rate"],
        "driver_next_trip_rate": rates["driver_next_trip_rate"],
        "helper_first_trip_rate": rates["helper_first_trip_rate"],
        "helper_next_trip_rate": rates["helper_next_trip_rate"],
        "source": rates["rate_source"],
        # Special trip with no category / lane rate: the coordinator types it.
        "no_rate": plan.profile is None and plan.lane_rule is None and plan.customer_rule is None,
    }
