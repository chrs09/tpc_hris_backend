"""Which driver/helper rate a trip pays.

Rules (tpc_trip_rate_rules) match a trip on any of: trip category, truck
type, lane (origin store + destination area), customer (a customer rate,
Customer Chart -> Rates, beats every other rule). Blank fields match
anything. For each rate, the most specific matching rule in effect on
the trip date wins (ties: the latest effective date); a rule that leaves
a rate blank passes it down to the next rule, and finally to the trip
category's own rate.

Example: category "Core no helpers" pays 565. A rule "Core no helpers +
Wingvan = 1,000" makes a wingvan trip pay 1,000, and a rule "Core no
helpers from Oct 14 = 602" raises every other truck from Oct 14 on.

Driver 1st is three parts: driver_first_trip_rate (basic), driver_allowance
and driver_other, each stored and overridden on its own -- a rule changing
only the basic keeps the allowance. Once resolved, driver_first_trip_rate is
the TOTAL a first trip pays (what payroll and the driver app read), with the
parts in driver_basic_rate / driver_allowance / driver_other.

Driver Next, Helper 1st and Helper Next work the same way with one "other"
part each (driver_next_other, helper_first_other, helper_next_other): once
resolved, the rate is the total and its basic is in driver_next_basic_rate /
helper_first_basic_rate / helper_next_basic_rate.

A 2-helper category can also have 1-helper rates, paid when the trip has
only 1 helper: one_helper_* for the helper (1st / Next, each with an other)
and one_helper_driver_* for the driver (1st with allowance + other, Next
with an other). A rate row is used when its basic is set (its parts blank
= 0); blank basic = the normal rate. On such a trip the driver_* / helper_*
keys hold the 1-helper rates and driver_rate_note / helper_rate_note say so.
"""

from datetime import date

from sqlalchemy.orm import Session

from app.models.trip_rate_rule import TripRateRule

RATE_FIELDS = (
    "driver_first_trip_rate",
    "driver_allowance",
    "driver_other",
    "driver_next_trip_rate",
    "helper_first_trip_rate",
    "helper_next_trip_rate",
    "driver_next_other",
    "helper_first_other",
    "helper_next_other",
    "one_helper_first_trip_rate",
    "one_helper_first_other",
    "one_helper_next_trip_rate",
    "one_helper_next_other",
    "one_helper_driver_first_trip_rate",
    "one_helper_driver_allowance",
    "one_helper_driver_other",
    "one_helper_driver_next_trip_rate",
    "one_helper_driver_next_other",
)

# Blank on the category means "not set" (use the normal rates), so these
# stay None instead of 0.
ONE_HELPER_FIELDS = (
    "one_helper_first_trip_rate",
    "one_helper_first_other",
    "one_helper_next_trip_rate",
    "one_helper_next_other",
    "one_helper_driver_first_trip_rate",
    "one_helper_driver_allowance",
    "one_helper_driver_other",
    "one_helper_driver_next_trip_rate",
    "one_helper_driver_next_other",
)
_OPTIONAL_FIELDS = set(ONE_HELPER_FIELDS)

# rate -> (its other part, where its basic goes once resolved).
_OTHER_PARTS = {
    "driver_next_trip_rate": ("driver_next_other", "driver_next_basic_rate"),
    "helper_first_trip_rate": ("helper_first_other", "helper_first_basic_rate"),
    "helper_next_trip_rate": ("helper_next_other", "helper_next_basic_rate"),
    "one_helper_first_trip_rate": ("one_helper_first_other", "one_helper_first_basic_rate"),
    "one_helper_next_trip_rate": ("one_helper_next_other", "one_helper_next_basic_rate"),
    "one_helper_driver_next_trip_rate": (
        "one_helper_driver_next_other",
        "one_helper_driver_next_basic_rate",
    ),
}

# Rate -> its 1-helper version: (rate, basic, its parts as normal -> 1-helper).
_ONE_HELPER = {
    "helper_first_trip_rate": (
        "one_helper_first_trip_rate",
        {"helper_first_basic_rate": "one_helper_first_basic_rate",
         "helper_first_other": "one_helper_first_other"},
    ),
    "helper_next_trip_rate": (
        "one_helper_next_trip_rate",
        {"helper_next_basic_rate": "one_helper_next_basic_rate",
         "helper_next_other": "one_helper_next_other"},
    ),
    "driver_first_trip_rate": (
        "one_helper_driver_first_trip_rate",
        {"driver_basic_rate": "one_helper_driver_basic_rate",
         "driver_allowance": "one_helper_driver_allowance",
         "driver_other": "one_helper_driver_other"},
    ),
    "driver_next_trip_rate": (
        "one_helper_driver_next_trip_rate",
        {"driver_next_basic_rate": "one_helper_driver_next_basic_rate",
         "driver_next_other": "one_helper_driver_next_other"},
    ),
}


def _base_rates(profile) -> dict:
    """A category's stored rates (0 when there's no category)."""
    rates = {}
    for field in RATE_FIELDS:
        value = getattr(profile, field, None) if profile else None
        if field in _OPTIONAL_FIELDS:
            rates[field] = float(value) if value is not None else None
        else:
            rates[field] = float(value or 0)
    return rates


def _helper_count(trip) -> int:
    helpers = getattr(trip, "trip_helpers", None)
    return len(helpers) if helpers is not None else 0

# How much each matched field counts towards "more specific".
_WEIGHTS = {
    "trip_rate_profile_id": 1,
    "truck_type_id": 2,
    "origin_store_id": 4,
    "destination_area": 4,
    # One exact outlet beats an area.
    "destination_store_id": 6,
    # A customer rate (Customer Chart) beats every lane / category rate.
    "customer_id": 20,
}


def load_rules(db: Session) -> list[TripRateRule]:
    return db.query(TripRateRule).all()


def _norm(value):
    return (value or "").strip().lower() or None


def trip_facts(trip) -> dict:
    """What a rule can match on, read from a trip (with its vehicle,
    category and destination store loaded or lazy-loadable)."""
    vehicle = getattr(trip, "vehicle_unit", None)
    destination = getattr(trip, "destination_store", None)
    return {
        "trip_rate_profile_id": trip.trip_rate_profile_id,
        "truck_type_id": vehicle.truck_type_id if vehicle else None,
        "origin_store_id": trip.origin_store_id,
        "destination_area": _norm(destination.area) if destination else None,
        "destination_store_id": trip.destination_store_id,
        "customer_id": getattr(trip, "customer_id", None),
    }


def _matches(rule: TripRateRule, facts: dict, on: date | None) -> int | None:
    """Specificity score when the rule applies, else None."""
    if on is not None and rule.effective_from and rule.effective_from > on:
        return None
    score = 0
    for field, weight in _WEIGHTS.items():
        wanted = getattr(rule, field)
        if field == "destination_area":
            wanted = _norm(wanted)
        if wanted is None:
            continue
        if facts.get(field) != wanted:
            return None
        score += weight
    return score


def describe_rule(rule: TripRateRule) -> str:
    parts = []
    if getattr(rule, "customer_id", None):
        customer = getattr(rule, "customer", None)
        parts.append(f"Customer rate: {customer.name}" if customer else "Customer rate")
    if rule.trip_rate_profile:
        parts.append(rule.trip_rate_profile.profile_name)
    if rule.truck_type:
        parts.append(rule.truck_type.name)
    if rule.origin_store_id or rule.destination_area or rule.destination_store_id:
        origin = rule.origin_store.name if rule.origin_store else "Any"
        to = (
            rule.destination_store.name
            if rule.destination_store
            else rule.destination_area or "Any"
        )
        parts.append(f"{origin} → {to}")
    label = " · ".join(parts) or "All trips"
    return f"{label} (from {rule.effective_from:%b %d, %Y})"


def _with_first_total(rates: dict) -> dict:
    """The stored basics move to *_basic_rate; each rate becomes what that
    trip pays (driver_first_trip_rate: basic + allowance + other; the rest:
    basic + other)."""
    basic = rates["driver_first_trip_rate"]
    one_basic = rates["one_helper_driver_first_trip_rate"]
    totals = {
        "driver_basic_rate": basic,
        "driver_first_trip_rate": round(basic + rates["driver_allowance"] + rates["driver_other"], 2),
        "one_helper_driver_basic_rate": one_basic,
        "one_helper_driver_first_trip_rate": (
            None
            if one_basic is None
            else round(
                one_basic
                + (rates["one_helper_driver_allowance"] or 0)
                + (rates["one_helper_driver_other"] or 0),
                2,
            )
        ),
    }
    for field, (other, basic_key) in _OTHER_PARTS.items():
        totals[basic_key] = rates[field]
        # A 1-helper rate not set stays None (the normal rate is paid).
        totals[field] = (
            None if rates[field] is None else round(rates[field] + (rates[other] or 0), 2)
        )
    return {**rates, **totals}


def _apply_one_helper(rates: dict) -> dict:
    """The trip has 1 helper on a 2-helper category: each driver / helper
    rate with a 1-helper version set pays that instead."""
    for normal, (one, parts) in _ONE_HELPER.items():
        if rates[one] is None:
            continue
        rates[normal] = rates[one]
        for part, one_part in parts.items():
            rates[part] = rates[one_part] or 0.0
        note = "driver_rate_note" if normal.startswith("driver_") else "helper_rate_note"
        rates[note] = "1-helper rate"
    return rates


def resolve_trip_rates(trip, on: date | None, rules: list[TripRateRule]) -> dict:
    """The four rates for this trip on `on` (its PH trip date), plus a
    short label of where the driver rate came from."""
    profile = trip.trip_rate_profile
    rates = _base_rates(profile)
    source = profile.profile_name if profile else None

    facts = trip_facts(trip)
    ranked = sorted(
        (
            (score, rule)
            for rule in rules
            if (score := _matches(rule, facts, on)) is not None
        ),
        key=lambda pair: (pair[0], pair[1].effective_from, pair[1].id),
        reverse=True,
    )
    for field in RATE_FIELDS:
        for _, rule in ranked:
            value = getattr(rule, field)
            if value is not None:
                rates[field] = float(value)
                if field == "driver_first_trip_rate":
                    source = describe_rule(rule)
                break

    resolved = {**_with_first_total(rates), "rate_source": source}
    # A customer rate is the whole rate: the category's 1-helper rates
    # don't replace it.
    customer_rate = any(getattr(rule, "customer_id", None) for _, rule in ranked)
    if (
        profile
        and not customer_rate
        and (getattr(profile, "helper_count", 0) or 0) >= 2
        and _helper_count(trip) == 1
    ):
        resolved = _apply_one_helper(resolved)
    return _apply_special(trip, resolved)


SPECIAL_RATE_LABEL = "One-off rate"

# role -> (its rates, their basics, their parts zeroed, its note).
_SPECIAL = {
    "driver": (
        ("driver_first_trip_rate", "driver_next_trip_rate"),
        ("driver_basic_rate", "driver_next_basic_rate"),
        ("driver_allowance", "driver_other", "driver_next_other"),
        "driver_rate_note",
    ),
    "helper": (
        ("helper_first_trip_rate", "helper_next_trip_rate"),
        ("helper_first_basic_rate", "helper_next_basic_rate"),
        ("helper_first_other", "helper_next_other"),
        "helper_rate_note",
    ),
}


def _apply_special(trip, rates: dict) -> dict:
    """A trip with a one-off rate typed (Trip.special_driver_rate /
    special_helper_rate) pays that per trip, 1st or next, in place of the
    category / lane rate -- all of it as the basic (no allowance / other)."""
    for role, (totals, basics, parts, note) in _SPECIAL.items():
        value = getattr(trip, f"special_{role}_rate", None)
        if value is None:
            continue
        amount = float(value)
        for key in (*totals, *basics):
            rates[key] = amount
        for key in parts:
            rates[key] = 0.0
        rates[note] = SPECIAL_RATE_LABEL
    return rates


def _is_category_only(rule: TripRateRule) -> bool:
    return not (
        rule.customer_id
        or rule.truck_type_id
        or rule.origin_store_id
        or rule.destination_area
        or rule.destination_store_id
    )


def category_rates(profile, rules: list[TripRateRule], on: date) -> dict:
    """A category's own rates on a date (no truck / lane): its base rates
    with the dated changes in effect then. For the Trip Categories cards."""
    facts = {
        "trip_rate_profile_id": profile.id,
        "truck_type_id": None,
        "origin_store_id": None,
        "destination_area": None,
        "destination_store_id": None,
        "customer_id": None,
    }
    rates = _base_rates(profile)
    since = None
    ranked = sorted(
        (
            (score, rule)
            for rule in rules
            if (score := _matches(rule, facts, on)) is not None
        ),
        key=lambda pair: (pair[0], pair[1].effective_from, pair[1].id),
        reverse=True,
    )
    for field in RATE_FIELDS:
        for _, rule in ranked:
            value = getattr(rule, field)
            if value is not None:
                rates[field] = float(value)
                since = max(since, rule.effective_from) if since else rule.effective_from
                break
    return {**_with_first_total(rates), "since": since.isoformat() if since else None}


def category_rate_changes(profile, rules: list[TripRateRule]) -> list[dict]:
    """This category's dated rate changes (category-only rules), newest
    first -- the ones set from the category card."""
    changes = [
        rule
        for rule in rules
        if rule.trip_rate_profile_id == profile.id and _is_category_only(rule)
    ]
    changes.sort(key=lambda r: r.effective_from, reverse=True)
    return [
        {
            "id": rule.id,
            "effective_from": rule.effective_from.isoformat(),
            **{
                field: float(getattr(rule, field)) if getattr(rule, field) is not None else None
                for field in RATE_FIELDS
            },
            "notes": rule.notes,
        }
        for rule in changes
    ]


# Shown wherever a trip's category is shown, for a trip paid by a lane rate
# alone (a lane tier's location with no trip profile).
LANE_RATE_LABEL = "Lane rate"


def category_label(trip) -> str | None:
    """The trip's category name, or LANE_RATE_LABEL when it has none."""
    profile = getattr(trip, "trip_rate_profile", None)
    if profile is not None:
        return profile.profile_name
    return LANE_RATE_LABEL if trip is not None else None


def lane_rule_for(origin_store_id, destination, vehicle, on, rules):
    """The lane rate (a rule with no category, its lane matching and a
    Driver 1st set) a trip from `origin_store_id` to `destination` in
    `vehicle` pays on `on`; None when there's none."""
    facts = {
        "trip_rate_profile_id": None,
        "truck_type_id": vehicle.truck_type_id if vehicle else None,
        "origin_store_id": origin_store_id,
        "destination_area": _norm(destination.area),
        "destination_store_id": destination.id,
        "customer_id": None,
    }
    ranked = sorted(
        (
            (score, rule)
            for rule in rules
            if rule.trip_rate_profile_id is None
            and rule.customer_id is None
            and (rule.origin_store_id or rule.destination_area or rule.destination_store_id)
            and rule.driver_first_trip_rate is not None
            and (score := _matches(rule, facts, on)) is not None
        ),
        key=lambda pair: (pair[0], pair[1].effective_from, pair[1].id),
        reverse=True,
    )
    return ranked[0][1] if ranked else None


def customer_rule_for(customer_id, profile_id, vehicle, on, rules):
    """A customer rate (Customer Chart) that pays a Driver 1st for this
    customer's trip -- its category (or any) and truck type (or any) --
    on `on`; None when there's none."""
    if not customer_id:
        return None
    truck_type_id = vehicle.truck_type_id if vehicle else None
    matching = [
        rule
        for rule in rules
        if rule.customer_id == customer_id
        and rule.driver_first_trip_rate is not None
        and (rule.trip_rate_profile_id is None or rule.trip_rate_profile_id == profile_id)
        and (rule.truck_type_id is None or rule.truck_type_id == truck_type_id)
        and (on is None or rule.effective_from <= on)
    ]
    matching.sort(
        key=lambda r: (bool(r.trip_rate_profile_id), bool(r.truck_type_id), r.effective_from, r.id),
        reverse=True,
    )
    return matching[0] if matching else None


# ---------------------------------------------------------------------------
# Carry next rate: after a first trip in a category with carry_next_rate
# ticked (e.g. KA), the person's succeeding trips that day pay the rate set
# for that succeeding category (TripCarryRate, dated), else the first
# category's own next rate. Payroll (PayrollList.jsx, via the attendance
# trip tickets' carry_rates) and the driver wallet use this.
# ---------------------------------------------------------------------------


def load_carry_rates(db: Session) -> list:
    from app.models.trip_carry_rate import TripCarryRate

    return db.query(TripCarryRate).order_by(TripCarryRate.effective_from.asc(), TripCarryRate.id.asc()).all()


def carry_rates_for(first_profile_id, on: date | None, rows: list, first_rates: dict) -> dict:
    """{succeeding profile id: rates} in effect on `on` after a first trip
    of `first_profile_id`, whose resolved rates are `first_rates`. A blank
    part falls back to the first trip's own next rate part."""
    if not first_profile_id or on is None:
        return {}
    latest = {}
    for row in rows:
        if row.first_profile_id == first_profile_id and row.effective_from <= on:
            latest[row.next_profile_id] = row  # rows are oldest first

    def part(value, fallback_key):
        return float(value) if value is not None else float(first_rates.get(fallback_key) or 0)

    out = {}
    for next_id, row in latest.items():
        d_basic = part(row.driver_next_basic, "driver_next_basic_rate")
        d_other = part(row.driver_next_other, "driver_next_other")
        h_basic = part(row.helper_next_basic, "helper_next_basic_rate")
        h_other = part(row.helper_next_other, "helper_next_other")
        out[next_id] = {
            "driver_next_trip_rate": round(d_basic + d_other, 2),
            "driver_next_basic_rate": d_basic,
            "driver_next_other": d_other,
            "helper_next_trip_rate": round(h_basic + h_other, 2),
            "helper_next_basic_rate": h_basic,
            "helper_next_other": h_other,
            "effective_from": row.effective_from.isoformat(),
        }
    return out
