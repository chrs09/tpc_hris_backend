# app/api/payroll/blocked_shipments.py
#
# Payroll -> Blocked shipments (superadmin only). Block a shipment number
# and its whole trip is left out of every pay run and of incentives (see
# app/services/blocked_shipments.py for where it's applied). Pay runs
# already generated keep their saved figures until regenerated; approved /
# locked / paid runs never change -- the endpoints below report both so
# the page can warn first. Every block / unblock needs a reason and is
# kept (an unblock keeps the row as history) and in System Logs.

from datetime import datetime

from fastapi import APIRouter, Body, Depends, HTTPException, Query
from sqlalchemy import or_
from sqlalchemy.orm import Session, joinedload

from app.core.database import get_db
from app.core.dependencies import require_superadmin
from app.models.blocked_shipment import BlockedShipment
from app.models.payroll_run import PayrollRun
from app.models.trips import Trip
from app.models.user import User
from app.services.blocked_shipments import active_blocks, shipment_numbers_of, trips_carrying
from app.services.trip_rates import category_label
from app.services.trip_source import trip_helpers
from app.utils.timezone import utc_to_ph
from app.utils.user_display import display_name

router = APIRouter(prefix="/payroll/blocked-shipments", tags=["Blocked Shipments"])

# Pay run statuses: still regenerable vs final (approved and on).
_GENERATED = {"GENERATED", "FOR_REVIEW", "CONTRIBUTIONS", "HEAD_REVIEW"}
_FINAL = {"APPROVED", "LOCKED", "PAID"}


def _ph(dt, fmt="%b %d, %Y, %I:%M %p"):
    return utc_to_ph(dt).strftime(fmt) if dt else None


def _pay_runs_with(db: Session, trip_id: int) -> list[dict]:
    """Generated / final pay runs whose saved figures include this trip."""
    rows = (
        db.query(PayrollRun)
        .filter(
            PayrollRun.snapshot.isnot(None),
            or_(
                PayrollRun.snapshot.like(f'%"trip_id":{trip_id},%'),
                PayrollRun.snapshot.like(f'%"trip_id":{trip_id}}}%'),
            ),
        )
        .all()
    )
    out = []
    for run in rows:
        status = (run.status or "").upper()
        if status not in _GENERATED | _FINAL:
            continue
        out.append(
            {
                "department": run.department,
                "cutoff_period": run.cutoff_period,
                "period": f"{run.period_start:%b %d} – {run.period_end:%b %d, %Y}",
                "status": status,
                # "generated": regenerate to drop it; "final": stays paid.
                "stage": "final" if status in _FINAL else "generated",
            }
        )
    return out


def _trip_info(db: Session, trip: Trip, blocks_by_no: dict, helpers: dict) -> dict:
    numbers = shipment_numbers_of(trip)
    return {
        "trip_id": trip.id,
        "trip_code": trip.trip_code,
        "shipment_numbers": numbers,
        "trip_date": _ph(trip.start_time or trip.created_at, "%b %d, %Y"),
        "trip_category": category_label(trip),
        "trip_status": getattr(trip.status, "value", trip.status),
        "driver_name": display_name(trip.driver) if trip.driver else None,
        "helpers": [h["name"] for h in helpers.get(trip.id, [])],
        # Active blocks on any of its numbers (one is enough for the trip).
        "blocks": [
            {"id": b.id, "shipment_no": b.shipment_no, "reason": b.reason}
            for n in numbers
            for b in blocks_by_no.get(n, [])
        ],
        "pay_runs": _pay_runs_with(db, trip.id),
    }


def _infos(db: Session, trips: list[Trip]) -> list[dict]:
    blocks_by_no: dict = {}
    for b in active_blocks(db):
        blocks_by_no.setdefault(b.shipment_no, []).append(b)
    helpers = trip_helpers(db, [t.id for t in trips])
    return [_trip_info(db, t, blocks_by_no, helpers) for t in trips]


def _block_row(db: Session, block: BlockedShipment, trips: list[Trip]) -> dict:
    by = db.get(User, block.blocked_by_user_id) if block.blocked_by_user_id else None
    return {
        "id": block.id,
        "shipment_no": block.shipment_no,
        "reason": block.reason,
        "blocked_by": display_name(by) if by else None,
        "blocked_at": _ph(block.blocked_at),
        "trips": _infos(db, trips),
    }


@router.get("")
def list_blocked_shipments(
    db: Session = Depends(get_db),
    current_user=Depends(require_superadmin),
):
    """Every shipment blocked now, with the trip(s) carrying it."""
    blocks = active_blocks(db)
    carrying = trips_carrying(db, [b.shipment_no for b in blocks])
    return {"blocks": [_block_row(db, b, carrying.get(b.shipment_no, [])) for b in blocks]}


@router.get("/lookup")
def lookup_shipment(
    q: str = Query(..., min_length=1),
    db: Session = Depends(get_db),
    current_user=Depends(require_superadmin),
):
    """Trips matching a shipment no. or trip code, with what blocking
    affects (crew, other shipments, pay runs holding it)."""
    term = q.strip()
    like = f"%{term}%"
    trips = (
        db.query(Trip)
        .options(joinedload(Trip.driver), joinedload(Trip.trip_rate_profile))
        .filter(or_(Trip.ticket_no.like(like), Trip.shipment_numbers.like(like), Trip.trip_code.like(like)))
        .order_by(Trip.id.desc())
        .limit(10)
        .all()
    )
    return {"query": term, "trips": _infos(db, trips)}


@router.get("/trip/{trip_id}")
def trip_block_status(
    trip_id: int,
    db: Session = Depends(get_db),
    current_user=Depends(require_superadmin),
):
    """One trip's block status (Trip Document / Trip Dashboard View)."""
    trip = db.get(Trip, trip_id)
    if not trip:
        raise HTTPException(status_code=404, detail="Trip not found.")
    return _infos(db, [trip])[0]


@router.post("")
def block_shipment(
    shipment_no: str = Body(..., embed=True),
    reason: str = Body(..., embed=True),
    db: Session = Depends(get_db),
    current_user=Depends(require_superadmin),
):
    number = (shipment_no or "").strip()
    reason = (reason or "").strip()
    if not number:
        raise HTTPException(status_code=400, detail="Enter the shipment number.")
    if not reason:
        raise HTTPException(status_code=400, detail="Enter why it's blocked.")
    if (
        db.query(BlockedShipment)
        .filter(BlockedShipment.shipment_no == number, BlockedShipment.unblocked_at.is_(None))
        .first()
    ):
        raise HTTPException(status_code=400, detail=f"Shipment {number} is already blocked.")
    block = BlockedShipment(
        shipment_no=number[:100],
        reason=reason[:1000],
        blocked_by_user_id=current_user.id,
        blocked_at=datetime.utcnow(),
    )
    db.add(block)
    db.commit()
    db.refresh(block)
    return _block_row(db, block, trips_carrying(db, [number]).get(number, []))


@router.post("/{block_id}/unblock")
def unblock_shipment(
    block_id: int,
    reason: str = Body(..., embed=True),
    db: Session = Depends(get_db),
    current_user=Depends(require_superadmin),
):
    reason = (reason or "").strip()
    if not reason:
        raise HTTPException(status_code=400, detail="Enter why it's unblocked.")
    block = db.get(BlockedShipment, block_id)
    if not block or block.unblocked_at is not None:
        raise HTTPException(status_code=400, detail="This shipment isn't blocked.")
    block.unblocked_at = datetime.utcnow()
    block.unblocked_by_user_id = current_user.id
    block.unblock_reason = reason[:1000]
    db.commit()
    return {"message": f"Shipment {block.shipment_no} unblocked."}
