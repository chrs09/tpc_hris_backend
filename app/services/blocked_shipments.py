"""Shipments blocked from payroll (Payroll -> Blocked shipments, superadmin).

A blocked shipment number takes its whole trip out of pay runs (the
/attendance/list trip tickets payroll is built from) and incentives
(incentive runs and reports). Matching is by number at read time, so a
number blocked before dispatch also blocks the trip that later carries it.
"""

import json

from sqlalchemy import or_
from sqlalchemy.orm import Session

from app.models.blocked_shipment import BlockedShipment
from app.models.trips import Trip


def shipment_numbers_of(trip: Trip) -> list[str]:
    """A trip's shipment numbers (Trip.shipment_numbers JSON list, else
    ticket_no for trips from before multi-shipment)."""
    if trip.shipment_numbers:
        try:
            return [str(x).strip() for x in json.loads(trip.shipment_numbers) if str(x).strip()]
        except (ValueError, TypeError):
            pass
    return [trip.ticket_no.strip()] if trip.ticket_no else []


def active_blocks(db: Session) -> list[BlockedShipment]:
    return (
        db.query(BlockedShipment)
        .filter(BlockedShipment.unblocked_at.is_(None))
        .order_by(BlockedShipment.blocked_at.desc())
        .all()
    )


def trips_carrying(db: Session, numbers) -> dict[str, list[Trip]]:
    """{shipment no: [trips carrying it]} for the given numbers."""
    numbers = {str(n).strip() for n in numbers if str(n or "").strip()}
    if not numbers:
        return {}
    conds = []
    for n in numbers:
        conds += [Trip.ticket_no == n, Trip.ticket_no.like(f"%{n}%"), Trip.shipment_numbers.like(f'%"{n}"%')]
    out: dict[str, list[Trip]] = {n: [] for n in numbers}
    for trip in db.query(Trip).filter(or_(*conds)).all():
        for n in set(shipment_numbers_of(trip)) & numbers:
            out[n].append(trip)
    return out


def blocked_trip_ids(db: Session) -> set[int]:
    """Ids of every trip carrying a blocked shipment number."""
    numbers = [b.shipment_no for b in active_blocks(db)]
    return {t.id for trips in trips_carrying(db, numbers).values() for t in trips}
