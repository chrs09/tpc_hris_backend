"""Store coordinates from where drivers actually unload.

Each unloading photo's GPS is saved on its stop (TripStop.lat_unload /
long_unload). From those points:

- A store with no coordinates (blank or 0,0) takes the first good point.
- After that, a new unloading photo moves it to where that driver
  unloaded (AUTO_LATEST) only when it's OUTSIDE the store's radius
  (allowed_radius_meters, e.g. 101+ m for a 100 m radius). Inside the
  radius nothing changes -- the driver was already in range. GPS less
  accurate than MAX_ACCURACY_M is ignored.
- Trip managers review every move on Customers -> Location history and
  can put any earlier spot back (PICKED).

Every change is logged (StoreLocationChange) with the old and new spot,
the store's radius, the trip, the driver and the GPS accuracy.
"""

from datetime import datetime
from statistics import median

from sqlalchemy.orm import Session

from app.models.store_location_change import StoreLocationChange
from app.models.trip_stops import TripStop
from app.models.trips import Trip
from app.services.gps_service import calculate_distance_meters

LOOKBACK_POINTS = 30
MAX_ACCURACY_M = 100  # readings less accurate than this are ignored
CLUSTER_RADIUS_M = 50
MIN_SAMPLES = 3
MIN_DRIVERS = 2
MIN_MOVE_M = 25
SUGGEST_FROM_M = 50

SOURCE_LABELS = {
    "AUTO_FIRST": "Set from the first unloading photo (store had no location)",
    "AUTO_LATEST": "Latest unloading photo",
    "AUTO_CONSENSUS": "Updated from drivers' unloading photos",
    "PICKED": "Put back from the history",
    "SUGGESTION_ACCEPTED": "Suggested location accepted",
    "MANUAL": "Edited by hand",
}


def has_location(store) -> bool:
    return (
        store.latitude is not None
        and store.longitude is not None
        and not (store.latitude == 0 and store.longitude == 0)
    )


def recent_points(db: Session, store_id: int, limit: int = LOOKBACK_POINTS) -> list[dict]:
    rows = (
        db.query(TripStop, Trip)
        .join(Trip, Trip.id == TripStop.trip_id)
        .filter(
            TripStop.store_id == store_id,
            TripStop.lat_unload.isnot(None),
            TripStop.long_unload.isnot(None),
        )
        .order_by(TripStop.unload_at.desc(), TripStop.id.desc())
        .limit(limit)
        .all()
    )
    points = []
    for stop, trip in rows:
        driver = trip.driver
        points.append(
            {
                "stop_id": stop.id,
                "trip_id": trip.id,
                "trip_code": trip.trip_code,
                "lat": stop.lat_unload,
                "long": stop.long_unload,
                "accuracy_m": stop.unload_accuracy_m,
                "at": stop.unload_at,
                "driver_id": trip.driver_id,
                "driver_name": (
                    (driver.employee and f"{driver.employee.first_name} {driver.employee.last_name}")
                    or driver.username
                )
                if driver
                else None,
            }
        )
    return points


def _usable(point) -> bool:
    return point["accuracy_m"] is None or point["accuracy_m"] <= MAX_ACCURACY_M


def measure(points: list[dict]) -> dict | None:
    """Where the recent good points agree: center, how many, how many
    drivers. None when there are no usable points."""
    good = [p for p in points if _usable(p)]
    if not good:
        return None
    mid_lat = median(p["lat"] for p in good)
    mid_long = median(p["long"] for p in good)
    cluster = [
        p
        for p in good
        if calculate_distance_meters(p["lat"], p["long"], mid_lat, mid_long) <= CLUSTER_RADIUS_M
    ]
    if not cluster:
        return None
    return {
        "lat": sum(p["lat"] for p in cluster) / len(cluster),
        "long": sum(p["long"] for p in cluster) / len(cluster),
        "samples": len(cluster),
        "drivers": len({p["driver_id"] for p in cluster}),
        "ignored": len(points) - len(cluster),
    }


def set_location(
    db: Session,
    store,
    lat: float,
    long: float,
    source: str,
    user=None,
    samples: int | None = None,
    drivers: int | None = None,
    note: str | None = None,
    point: dict | None = None,
):
    db.add(
        StoreLocationChange(
            store_id=store.id,
            old_latitude=store.latitude if has_location(store) else None,
            old_longitude=store.longitude if has_location(store) else None,
            new_latitude=lat,
            new_longitude=long,
            source=source,
            sample_count=samples,
            driver_count=drivers,
            note=note,
            radius_m=store.allowed_radius_meters,
            trip_id=point.get("trip_id") if point else None,
            driver_name=point.get("driver_name") if point else None,
            accuracy_m=point.get("accuracy_m") if point else None,
            changed_by_user_id=user.id if user else None,
            created_at=datetime.utcnow(),
        )
    )
    store.latitude = lat
    store.longitude = long


def update_from_unloading(db: Session, store) -> str | None:
    """Run after an unloading photo is saved: the store moves to where
    this driver unloaded. Returns the change source when it moved."""
    if store is None or store.is_hub:
        return None
    points = recent_points(db, store.id, limit=1)
    latest = points[0] if points else None
    if not latest or not _usable(latest):
        return None
    if not has_location(store):
        set_location(db, store, latest["lat"], latest["long"], "AUTO_FIRST", samples=1, drivers=1, point=latest)
        return "AUTO_FIRST"
    moved = calculate_distance_meters(latest["lat"], latest["long"], store.latitude, store.longitude)
    radius = store.allowed_radius_meters or 100
    if moved <= radius:
        return None  # in range: keep the saved spot
    note = (
        f"Moved {int(moved)} m to where {latest['driver_name'] or 'the driver'} unloaded "
        f"(outside the {radius} m radius)"
    )
    set_location(
        db, store, latest["lat"], latest["long"], "AUTO_LATEST",
        samples=1, drivers=1, note=note + ".", point=latest,
    )
    return "AUTO_LATEST"


def suggestion(db: Session, store) -> dict | None:
    """No longer offered: every unloading photo moves the store itself."""
    return None


def measured_spot(db: Session, store) -> dict | None:
    """Where the recent good points agree (kept for reference)."""
    m = measure(recent_points(db, store.id))
    if not m:
        return None
    if not has_location(store):
        return {**m, "distance_m": None}
    distance = calculate_distance_meters(m["lat"], m["long"], store.latitude, store.longitude)
    if distance < SUGGEST_FROM_M:
        return None
    return {**m, "distance_m": int(distance)}
