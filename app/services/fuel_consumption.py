"""Fleet Management -> Fuel Consumption: average km per liter per vehicle
type and per vehicle, by week or by month.

Source: the drivers' fuel requests (app/models/fuel_request.py). Each one
has the unit's odometer reading (typed by the driver with the photo) and,
once fueled, the liters on the receipt (actual_liters, else the liters
the code was issued for).

How it's measured (fill-up to fill-up):
- per unit, its fill-ups in odometer order;
- between two fill-ups the unit ran (odometer now - odometer before) km
  on the fuel put in at the earlier fill-up;
- that run counts in the week / month of the later fill-up;
- km/L = km run / liters used; P/km = cost of those liters / km run.
A type's (and the fleet's) average is total km / total liters of its
units, so a unit with more km weighs more than one barely used.
Runs that make no sense are left out and counted as "skipped": odometer
not higher than before, more than MAX_KM_PER_RUN km, or no liters.
"""

from collections import defaultdict
from datetime import date, datetime, time, timedelta

from sqlalchemy import or_
from sqlalchemy.orm import Session, joinedload

from app.models.fuel_request import FuelRequest
from app.models.vehicle_unit import VehicleUnit
from app.utils.timezone import ph_to_utc, utc_to_ph

FUELED = ("receipt_submitted", "completed", "returned")
MAX_KM_PER_RUN = 3000
# How far back to look for a unit's previous fill-up before the range.
LOOKBACK_DAYS = 120


def _week_start(day: date) -> date:
    return day - timedelta(days=day.weekday())  # Monday


def _period_key(day: date, group: str) -> str:
    if group == "week":
        return _week_start(day).isoformat()
    return day.strftime("%Y-%m")


def periods(start: date, end: date, group: str) -> list[dict]:
    out = []
    if group == "week":
        cur = _week_start(start)
        while cur <= end:
            last = cur + timedelta(days=6)
            label = (
                f"{cur.strftime('%b %d')}–{last.strftime('%d')}"
                if cur.month == last.month
                else f"{cur.strftime('%b %d')}–{last.strftime('%b %d')}"
            )
            out.append({"key": cur.isoformat(), "label": label,
                        "from": cur.isoformat(), "to": last.isoformat()})
            cur += timedelta(days=7)
    else:
        cur = start.replace(day=1)
        while cur <= end:
            nxt = (cur.replace(day=28) + timedelta(days=4)).replace(day=1)
            out.append({"key": cur.strftime("%Y-%m"), "label": cur.strftime("%b %Y"),
                        "from": cur.isoformat(), "to": (nxt - timedelta(days=1)).isoformat()})
            cur = nxt
    return out


def _liters(r: FuelRequest) -> float:
    return float(r.actual_liters or r.liters or 0)


def _empty():
    return {"km": 0.0, "liters": 0.0, "amount": 0.0, "runs": 0,
            "fills": 0, "fill_liters": 0.0, "fill_amount": 0.0}


def _finish(cell: dict) -> dict:
    km, liters = cell["km"], cell["liters"]
    return {
        "km": round(km, 1),
        "liters": round(liters, 2),
        "runs": cell["runs"],
        "km_per_liter": round(km / liters, 2) if liters else None,
        "liters_per_100km": round(liters / km * 100, 2) if km else None,
        "cost_per_km": round(cell["amount"] / km, 2) if km and cell["amount"] else None,
        # Fueled in this period (whether or not a run could be measured).
        "fills": cell["fills"],
        "fill_liters": round(cell["fill_liters"], 2),
        "fill_amount": round(cell["fill_amount"], 2),
    }


def report(db: Session, start: date, end: date, group: str = "month") -> dict:
    group = "week" if group == "week" else "month"
    lo = ph_to_utc(datetime.combine(start - timedelta(days=LOOKBACK_DAYS), time.min))
    hi = ph_to_utc(datetime.combine(end, time.max))
    units = {
        u.id: u
        for u in db.query(VehicleUnit).options(joinedload(VehicleUnit.truck_type)).all()
    }
    by_plate = {
        (u.plate_number or "").replace(" ", "").replace("-", "").upper(): u.id
        for u in units.values() if u.plate_number
    }

    rows = (
        db.query(FuelRequest)
        .filter(
            FuelRequest.status.in_(FUELED),
            FuelRequest.odometer_reading.isnot(None),
            FuelRequest.created_at >= lo,
            FuelRequest.created_at <= hi,
            or_(FuelRequest.actual_liters.isnot(None), FuelRequest.liters.isnot(None)),
        )
        .all()
    )
    fills = defaultdict(list)
    for r in rows:
        unit_id = r.vehicle_unit_id or by_plate.get(
            (r.plate_number or "").replace(" ", "").replace("-", "").upper()
        )
        if unit_id in units:
            fills[unit_id].append(r)

    per_unit = defaultdict(lambda: defaultdict(_empty))  # unit -> period -> cell
    skipped = defaultdict(int)
    keys = {p["key"] for p in periods(start, end, group)}

    for unit_id, items in fills.items():
        items.sort(key=lambda r: (r.created_at, r.id))
        prev = None
        for r in items:
            day = utc_to_ph(r.created_at).date()
            in_range = start <= day <= end
            key = _period_key(day, group)
            if in_range and key in keys:
                cell = per_unit[unit_id][key]
                cell["fills"] += 1
                cell["fill_liters"] += _liters(r)
                cell["fill_amount"] += float(r.actual_price or 0)
            if prev is not None and in_range and key in keys:
                km = (r.odometer_reading or 0) - (prev.odometer_reading or 0)
                liters = _liters(prev)
                if km <= 0 or km > MAX_KM_PER_RUN or liters <= 0:
                    skipped[unit_id] += 1
                else:
                    cell = per_unit[unit_id][key]
                    cell["km"] += km
                    cell["liters"] += liters
                    cell["amount"] += float(prev.actual_price or 0)
                    cell["runs"] += 1
            prev = r

    def add(target, cell):
        for k, v in cell.items():
            target[k] += v

    unit_rows, type_cells, type_units = [], defaultdict(lambda: defaultdict(_empty)), defaultdict(set)
    fleet = defaultdict(_empty)
    for unit_id, cells in per_unit.items():
        unit = units[unit_id]
        type_name = unit.truck_type.name if unit.truck_type else "No type"
        total = _empty()
        for key, cell in cells.items():
            add(total, cell)
            add(type_cells[type_name][key], cell)
            add(fleet[key], cell)
        type_units[type_name].add(unit_id)
        unit_rows.append({
            "unit_id": unit_id,
            "unit_code": unit.unit_code,
            "plate_number": unit.plate_number,
            "truck_type": type_name,
            "periods": {k: _finish(c) for k, c in cells.items()},
            "total": _finish(total),
            "skipped": skipped.get(unit_id, 0),
        })
    unit_rows.sort(key=lambda r: (r["truck_type"], r["plate_number"] or r["unit_code"] or ""))

    type_rows = []
    for name, cells in type_cells.items():
        total = _empty()
        for cell in cells.values():
            add(total, cell)
        type_rows.append({
            "truck_type": name,
            "units": len(type_units[name]),
            "periods": {k: _finish(c) for k, c in cells.items()},
            "total": _finish(total),
        })
    type_rows.sort(key=lambda r: r["truck_type"])

    fleet_total = _empty()
    for cell in fleet.values():
        add(fleet_total, cell)

    return {
        "group": group,
        "from": start.isoformat(),
        "to": end.isoformat(),
        "periods": periods(start, end, group),
        "by_type": type_rows,
        "by_unit": unit_rows,
        "fleet": {"periods": {k: _finish(c) for k, c in fleet.items()}, "total": _finish(fleet_total)},
        "skipped": sum(skipped.values()),
        "max_km_per_run": MAX_KM_PER_RUN,
    }
