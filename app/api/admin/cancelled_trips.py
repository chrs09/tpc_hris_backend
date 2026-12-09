# app/api/admin/cancelled_trips.py
#
# Cancelled Trips (Trip Management): every cancelled trip, who cancelled
# it, when and why -- and where its shipment number went afterwards. A
# cancelled trip frees its numbers, so the same shipment is usually
# dispatched again on another trip; that trip's number may later have been
# corrected (Trip Dashboard edit, superadmin number fix, approved Trip
# Correction). Each lead follows those renames to the trip that carries
# the shipment now.

import json
import re
from datetime import datetime, timedelta

from fastapi import APIRouter, Depends, Query
from sqlalchemy.orm import Session, joinedload

from app.core.database import get_db
from app.core.dependencies import require_role_or_module
from app.models.notification import Notification
from app.models.trip_bypass_log import TripBypassLog
from app.models.trip_correction import TripCorrection
from app.models.trips import Trip, TripStatus
from app.models.user import User
from app.services.hub_scope import allowed_trip_groups, scope_trips
from app.utils.timezone import utc_to_ph
from app.utils.user_display import display_name

router = APIRouter(prefix="/admin/cancelled-trips", tags=["Cancelled Trips"])

_require_access = require_role_or_module(
    roles=["admin", "superadmin", "coordinator_admin", "coordinator"],
    module_key=["trip_management.cancelled_trips", "trip_management.trip_dashboard"],
)

MARKER_RE = re.compile(r"\s*\(cancelled #\d+\)\s*$")

# How the trip was cancelled (TripBypassLog.action -> stage).
STAGES = {
    "cancel": "Not started",
    "cancel-active": "On the road",
    "manual-entry-rejected": "Manual entry rejected",
    "reject-approval": "Rejected at approval",
}

# Shipment number renames as they are written in the trip log.
FIX_RE = re.compile(r"^Shipment number ((?:\S+ -> \S+)(?:, \S+ -> \S+)*)\.")
DISPATCH_EDIT_RE = re.compile(r"shipment numbers \(([^)]*) -> ([^)]*)\)")


def _numbers(trip) -> list[str]:
    if trip.shipment_numbers:
        try:
            return [str(n) for n in json.loads(trip.shipment_numbers)]
        except (TypeError, ValueError):
            pass
    return [MARKER_RE.sub("", trip.ticket_no)] if trip.ticket_no else []


def _store_ids(trip) -> set:
    try:
        return {int(i) for i in json.loads(trip.planned_store_ids or "[]")}
    except (TypeError, ValueError):
        return set()


def _ph(dt, fmt="%b %d, %Y %I:%M %p"):
    return utc_to_ph(dt).strftime(fmt) if dt else None


def _is_cancelled(trip) -> bool:
    return trip.status == TripStatus.CANCELLED


@router.get("")
def list_cancelled_trips(
    date_from: str | None = Query(None, description="YYYY-MM-DD, cancel date (PH)"),
    date_to: str | None = Query(None),
    search: str | None = Query(None),
    stage: str | None = Query(None),
    page: int = Query(1, ge=1),
    per_page: int = Query(20, ge=1, le=200),
    db: Session = Depends(get_db),
    current_user: User = Depends(_require_access),
):
    """Cancelled trips, newest cancel first: who dispatched it, who
    cancelled it (and at what stage), the reason, and where each of its
    shipment numbers is now."""
    cancelled = (
        scope_trips(db.query(Trip), allowed_trip_groups(db, current_user))
        .filter(Trip.status == TripStatus.CANCELLED)
        .all()
    )
    ids = [t.id for t in cancelled]

    # ---- who cancelled it
    logs = {}
    if ids:
        for log in (
            db.query(TripBypassLog)
            .filter(TripBypassLog.trip_id.in_(ids), TripBypassLog.action.in_(list(STAGES)))
            .order_by(TripBypassLog.created_at.asc())
        ):
            logs[log.trip_id] = log
    # Trips rejected at approval before that was logged: the reviewer is
    # on the trip's completion notice.
    rejected = {}
    missing = [i for i in ids if i not in logs]
    if missing:
        for n in db.query(Notification).filter(
            Notification.trip_id.in_(missing),
            Notification.type == "TRIP_COMPLETED",
            Notification.status == "REJECTED",
        ):
            rejected[n.trip_id] = n

    # ---- every trip's numbers, and every number rename on record
    all_trips = {
        t.id: t
        for t in db.query(
            Trip.id, Trip.trip_code, Trip.status, Trip.ticket_no, Trip.shipment_numbers,
            Trip.driver_id, Trip.created_at, Trip.start_time, Trip.planned_store_ids,
        )
    }
    carriers = {}  # number -> live trip ids carrying it now
    for t in all_trips.values():
        if _is_cancelled(t):
            continue
        for n in _numbers(t):
            carriers.setdefault(n, []).append(t.id)

    renames = {}  # old number -> [{trip_id, new, by_id, at, source}]

    def add_rename(old, new, trip_id, by_id, at, source):
        old, new = old.strip(), new.strip()
        if old and new and old != new:
            renames.setdefault(old, []).append(
                {"trip_id": trip_id, "new": new, "by_id": by_id, "at": at, "source": source}
            )

    for log in db.query(TripBypassLog).filter(
        TripBypassLog.action == "edit",
        TripBypassLog.reason.like("%hipment number%"),
    ):
        m = FIX_RE.match(log.reason or "")
        if m:
            for pair in m.group(1).split(", "):
                old, new = pair.split(" -> ")
                add_rename(old, new, log.trip_id, log.performed_by_user_id, log.created_at, "Number fix")
        m = DISPATCH_EDIT_RE.search(log.reason or "")
        if m:
            olds, news = m.group(1).split(", "), m.group(2).split(", ")
            for old, new in zip(olds, news):
                add_rename(old, new, log.trip_id, log.performed_by_user_id, log.created_at, "Dispatch edit")
    for c in db.query(TripCorrection).filter(
        TripCorrection.status == "approved",
        TripCorrection.requested.like("%shipment_numbers%"),
    ):
        try:
            olds = json.loads(c.original or "{}").get("shipment_numbers") or []
            news = json.loads(c.requested or "{}").get("shipment_numbers") or []
        except (TypeError, ValueError, AttributeError):
            continue
        for old, new in zip(olds, news):
            add_rename(str(old), str(new), c.trip_id, c.decided_by_user_id, c.decided_at, "Trip correction")

    # ---- names
    user_ids = set()
    for t in cancelled:
        user_ids.update([t.driver_id, t.dispatched_by_user_id])
    for log in logs.values():
        user_ids.add(log.performed_by_user_id)
    for n in rejected.values():
        user_ids.add(n.reviewed_by_admin_id)
    for items in renames.values():
        user_ids.update(r["by_id"] for r in items)
    user_ids.discard(None)
    users = {
        u.id: u
        for u in db.query(User).options(joinedload(User.employee)).filter(User.id.in_(user_ids))
    } if user_ids else {}

    def name(uid):
        return display_name(users.get(uid)) if uid else None

    def trip_ref(trip_id, number):
        t = all_trips.get(trip_id)
        status = t.status.value if t and hasattr(t.status, "value") else (t.status if t else None)
        return {
            "trip_id": trip_id,
            "trip_code": t.trip_code if t else None,
            "status": status,
            "number": number,
            "trip_date": _ph(t.start_time or t.created_at, "%b %d, %Y") if t else None,
        }

    def follow(number, own_id):
        """Where a cancelled trip's shipment number is now: live trips
        carrying it, following any renames (up to 5 steps)."""
        leads, seen = [], {number}
        frontier = [(number, [])]
        for _ in range(6):
            nxt = []
            for num, path in frontier:
                for tid in carriers.get(num, []):
                    if tid != own_id:
                        leads.append({**trip_ref(tid, num), "via": path, "likely": False})
                for r in renames.get(num, []):
                    if r["trip_id"] == own_id or r["new"] in seen:
                        continue
                    seen.add(r["new"])
                    step = {
                        "old": num,
                        "new": r["new"],
                        "source": r["source"],
                        "by": name(r["by_id"]),
                        "at": _ph(r["at"]),
                        "trip_code": (all_trips.get(r["trip_id"]).trip_code if all_trips.get(r["trip_id"]) else None),
                    }
                    if not carriers.get(r["new"]):
                        # Renamed on a trip that was itself cancelled later.
                        leads.append({**trip_ref(r["trip_id"], r["new"]), "via": path + [step], "likely": False})
                    nxt.append((r["new"], path + [step]))
            frontier = nxt
            if not frontier:
                break
        unique = {}
        for lead in leads:
            unique.setdefault((lead["trip_id"], lead["number"]), lead)
        return list(unique.values())

    rows = []
    for t in cancelled:
        log = logs.get(t.id)
        rej = rejected.get(t.id)
        if log:
            stage_label = STAGES.get(log.action, log.action)
            by_id, at, reason = log.performed_by_user_id, log.created_at, log.reason
        elif rej:
            stage_label = STAGES["reject-approval"]
            by_id, at, reason = rej.reviewed_by_admin_id, rej.reviewed_at, None
        else:
            stage_label, by_id, at, reason = "Unknown", None, None, None

        numbers = _numbers(t)
        leads = []
        for n in numbers:
            leads.extend(follow(n, t.id))

        # No trace by number: the same driver's next trip to the same
        # store, dispatched soon after the cancel, is likely the re-dispatch
        # (typed with a different number).
        if not leads:
            when = at or t.created_at
            stores = _store_ids(t)
            best = None
            for other in all_trips.values():
                if other.id == t.id or _is_cancelled(other) or other.driver_id != t.driver_id:
                    continue
                if not other.created_at or not when:
                    continue
                if not (when - timedelta(hours=12) <= other.created_at <= when + timedelta(hours=48)):
                    continue
                if stores and not (stores & _store_ids(other)):
                    continue
                gap = abs((other.created_at - when).total_seconds())
                if best is None or gap < best[0]:
                    best = (gap, other)
            if best:
                other = best[1]
                leads.append({**trip_ref(other.id, ", ".join(_numbers(other))), "via": [], "likely": True})

        rows.append({
            "id": t.id,
            "trip_code": t.trip_code,
            "shipment_numbers": numbers,
            "driver": name(t.driver_id),
            "dispatched_by": name(t.dispatched_by_user_id),
            "dispatched_at": _ph(t.created_at),
            "trip_date": _ph(t.start_time or t.created_at, "%b %d, %Y"),
            "stage": stage_label,
            "cancelled_by": name(by_id),
            "cancelled_at": _ph(at),
            "cancelled_on": utc_to_ph(at).date().isoformat() if at else None,
            "_sort": at or t.created_at or datetime.min,
            "_day": utc_to_ph(at or t.created_at).date().isoformat() if (at or t.created_at) else None,
            "reason": reason,
            "now_on": leads,
        })

    # ---- filters
    def keep(r):
        day = r["_day"]
        if date_from and (not day or day < date_from):
            return False
        if date_to and (not day or day > date_to):
            return False
        if stage and r["stage"] != stage:
            return False
        if search:
            q = search.strip().lower()
            hay = " ".join(
                str(x or "")
                for x in [
                    r["trip_code"], " ".join(r["shipment_numbers"]), r["driver"],
                    r["dispatched_by"], r["cancelled_by"], r["reason"],
                    " ".join(f"{l['number']} {l['trip_code'] or ''}" for l in r["now_on"]),
                ]
            ).lower()
            if q not in hay:
                return False
        return True

    rows = [r for r in rows if keep(r)]
    rows.sort(key=lambda r: r["_sort"], reverse=True)
    counts = {}
    for r in rows:
        counts[r["stage"]] = counts.get(r["stage"], 0) + 1
    total = len(rows)
    start = (page - 1) * per_page
    items = rows[start : start + per_page]
    for r in items:
        r.pop("_sort", None)
        r.pop("_day", None)
    return {
        "items": items,
        "total": total,
        "page": page,
        "per_page": per_page,
        "counts": counts,
        "redispatched": sum(1 for r in rows if r["now_on"]),
    }
