# app/api/admin/stores.py

from datetime import datetime
from typing import List, Optional

from fastapi import APIRouter, Depends, File, HTTPException, UploadFile
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session, joinedload

from app.core.database import get_db
from app.core.dependencies import get_current_trip_manager, require_role_or_module
from app.models.trip_stops import TripStop
from app.models.TripRate import TripRateProfile
from app.models.stores import Store, StoreProfile
from app.models.supplier import Supplier
from app.models.notification import Notification
from app.models.trips import Trip
from app.services.gps_service import calculate_distance_meters
from app.services.file_service import FileService

ALLOWED_STORE_PHOTO_CONTENT_TYPES = {"image/png", "image/jpeg", "image/webp"}

router = APIRouter(prefix="/admin/stores", tags=["Admin Stores"])

STORE_PROFILE_CHOICES = [
    StoreProfile.DP.value,
    StoreProfile.KD.value,
    StoreProfile.KA.value,
    StoreProfile.PUP.value,
    StoreProfile.WS.value,
]


class StoreBase(BaseModel):
    name: str = Field(..., min_length=1)
    latitude: float
    longitude: float
    allowed_radius_meters: int = 100
    required_helper: int = 0
    profile: str = StoreProfile.DP.value

    class Config:
        orm_mode = True


class ApproveStoreRequest(BaseModel):
    name: str = Field(..., min_length=1)
    allowed_radius_meters: int = 100
    required_helper: int = 0
    profile: str = StoreProfile.DP.value

    class Config:
        orm_mode = True


class StoreCreateRequest(BaseModel):
    name: str
    address: Optional[str] = None
    outlet_number: Optional[str] = None
    latitude: float
    longitude: float
    allowed_radius_meters: int
    required_helper: int
    trip_rate_profile_id: int          # ADD THIS
    profile: Optional[str] = None      # can stay for now, or remove if you're ready
    # Marks this store as a hub/origin location (yard, plant, satellite
    # office) instead of a delivery destination. Required by
    # app/api/driver/trips.py's get_available_stores() (hides hubs from
    # the "select store" dropdown) and complete_trip() (a trip can only
    # be completed near a hub).
    is_hub: bool = False
    # Area the store is in (e.g. Consolacion, Bohol) -- a lane's
    # destination for trip rates.
    area: Optional[str] = None
    # Also a supplier (listed in Suppliers, can be a trip start point).
    is_supplier: bool = False
    # A customer; customer, supplier or both (at least one).
    is_customer: bool = True
    # Creating a location for an existing supplier (Suppliers page ->
    # "Add map location"): link it to that supplier.
    supplier_id: Optional[int] = None

class StoreUpdateRequest(BaseModel):
    name: Optional[str] = None
    address: Optional[str] = None
    outlet_number: Optional[str] = None
    latitude: Optional[float] = None
    longitude: Optional[float] = None
    allowed_radius_meters: Optional[int] = None
    required_helper: Optional[int] = None
    trip_rate_profile_id: Optional[int] = None
    profile: Optional[str] = None
    is_hub: Optional[bool] = None
    area: Optional[str] = None
    is_supplier: Optional[bool] = None
    is_customer: Optional[bool] = None

    class Config:
        orm_mode = True

class BulkStoreItem(BaseModel):
    name: str = Field(..., min_length=1)
    profile: str


class BulkStoreCreateRequest(BaseModel):
    stores: List[BulkStoreItem]


def validate_profile(profile: str) -> None:
    if profile not in STORE_PROFILE_CHOICES:
        raise HTTPException(
            status_code=400,
            detail=(
                "Invalid profile. "
                f"Valid choices are: {', '.join(STORE_PROFILE_CHOICES)}"
            ),
        )


def validate_store_payload(payload: StoreBase) -> None:
    if payload.allowed_radius_meters <= 0:
        raise HTTPException(
            status_code=400, detail="Allowed radius must be greater than zero."
        )

    if payload.required_helper < 0:
        raise HTTPException(
            status_code=400, detail="Required helper must be zero or greater."
        )

    # validate_profile(payload.profile)


def build_store_response(store: Store) -> dict:
    return {
        "id": store.id,
        "name": store.name,
        "address": store.address,
        "outlet_number": store.outlet_number,
        "photo_url": store.photo_url,
        "latitude": store.latitude,
        "longitude": store.longitude,
        "allowed_radius_meters": store.allowed_radius_meters,
        "required_helper": store.required_helper,
        "profile": store.profile,
        "is_hub": store.is_hub,
        "area": store.area,
        "is_supplier": bool(store.is_supplier),
        "is_customer": bool(store.is_customer),
        "trip_rate_profile_id": store.trip_rate_profile_id,
        # Customer Chart: its tier and customer (None = unassigned).
        "customer_tier_id": store.customer_tier_id,
        # Every tier it's in (home first) -- Trip Dispatch lists it under each.
        "customer_tier_ids": [store.customer_tier_id] * bool(store.customer_tier_id)
        + [l.customer_tier_id for l in (store.extra_tier_links or []) if l.customer_tier_id != store.customer_tier_id],
        "customer_id": store.customer_tier.customer_id if store.customer_tier else None,
        "customer_tier_name": store.customer_tier.name if store.customer_tier else None,
        "customer_name": (
            store.customer_tier.customer.name if store.customer_tier else None
        ),
    }


def _ensure_customer_or_supplier(store: Store) -> None:
    """A location is a customer, a supplier, or both -- never neither
    (hubs are their own kind, set on the Hubs page)."""
    if not store.is_hub and not store.is_customer and not store.is_supplier:
        raise HTTPException(
            status_code=400, detail="Tick Customer, Supplier, or both."
        )


def sync_supplier_link(db: Session, store: Store, supplier_id: int | None = None):
    """A location marked "Also a supplier" has a Supplier record linked
    to it (created if needed); unmarking it unlinks that record (the
    supplier itself stays in Suppliers)."""
    linked = db.query(Supplier).filter(Supplier.store_id == store.id).all()
    if store.is_supplier:
        if supplier_id:
            supplier = db.query(Supplier).filter(Supplier.id == supplier_id).first()
            if not supplier:
                raise HTTPException(status_code=404, detail="Supplier not found.")
            supplier.store_id = store.id
        elif not linked:
            db.add(
                Supplier(
                    name=store.name,
                    address=store.address,
                    store_id=store.id,
                    is_active=True,
                )
            )
    else:
        for supplier in linked:
            supplier.store_id = None


# ==========================================
# GET ALL UNKNOWN STOPS (REQUIRES REVIEW)
# ==========================================
@router.get("/unknown-stops")
def get_unknown_stops(
    db: Session = Depends(get_db), current_admin=Depends(require_role_or_module(roles=["admin", "superadmin", "coordinator_admin"], module_key="customers.customers"))
):
    """
    Returns all trip stops that were checked-in
    at unregistered store locations.
    """

    stops = (
        db.query(TripStop)
        .options(joinedload(TripStop.trip).joinedload(Trip.driver))
        .filter(TripStop.requires_review)
        .order_by(TripStop.check_in_time.desc())
        .all()
    )

    return [
        {
            "stop_id": stop.id,
            "trip_id": stop.trip_id,
            "username": stop.trip.driver.username,
            "lat_in": stop.lat_in,
            "long_in": stop.long_in,
            "check_in_time": stop.check_in_time,
        }
        for stop in stops
    ]


# ==========================================
# APPROVE UNKNOWN STOP & CREATE STORE
# ==========================================
@router.post("/approve-from-stop/{stop_id}")
def approve_store_from_stop(
    stop_id: int,
    payload: ApproveStoreRequest,
    db: Session = Depends(get_db),
    current_admin=Depends(require_role_or_module(roles=["admin", "superadmin", "coordinator_admin"], module_key="customers.customers")),
):
    """
    Converts an unknown trip stop into a registered store.
    """

    try:
        # ----------------------------------------
        # 1️⃣ Fetch Stop
        # ----------------------------------------
        stop = (
            db.query(TripStop)
            .filter(TripStop.id == stop_id, TripStop.requires_review)
            .first()
        )

        if not stop:
            raise HTTPException(
                status_code=404, detail="Stop not found or already approved."
            )

        if stop.lat_in is None or stop.long_in is None:
            raise HTTPException(status_code=400, detail="Invalid stop coordinates.")

        store_name = payload.name.strip()
        if not store_name:
            raise HTTPException(status_code=400, detail="Store name is required.")

        validate_store_payload(payload)

        existing_name = db.query(Store).filter(Store.name == store_name).first()
        if existing_name:
            raise HTTPException(status_code=400, detail="Store name already exists.")

        existing_stores = db.query(Store).all()
        for store in existing_stores:
            if store.latitude == 0 and store.longitude == 0:
                continue

            distance = calculate_distance_meters(
                stop.lat_in, stop.long_in, store.latitude, store.longitude
            )

            if distance <= store.allowed_radius_meters:
                raise HTTPException(
                    status_code=400, detail="A store already exists near this location."
                )

        new_store = Store(
            name=store_name,
            latitude=stop.lat_in,
            longitude=stop.long_in,
            allowed_radius_meters=payload.allowed_radius_meters,
            required_helper=payload.required_helper,
            profile=payload.profile,
        )

        db.add(new_store)
        db.flush()  # 🔥 Ensures new_store.id exists before linking

        stop.store_id = new_store.id
        stop.requires_review = False

        notification = (
            db.query(Notification)
            .filter(
                Notification.trip_stop_id == stop.id,
                Notification.type == "UNREGISTERED_STORE",
                Notification.status == "PENDING",
            )
            .first()
        )

        if notification:
            notification.status = "APPROVED"
            notification.reviewed_by_admin_id = current_admin.id
            notification.reviewed_at = datetime.utcnow()

        unknown_stops = db.query(TripStop).filter(TripStop.requires_review).all()

        for s in unknown_stops:
            if s.lat_in is None or s.long_in is None:
                continue

            distance = calculate_distance_meters(
                s.lat_in, s.long_in, new_store.latitude, new_store.longitude
            )

            if distance <= new_store.allowed_radius_meters:
                s.store_id = new_store.id
                s.requires_review = False

        db.commit()

        return {
            "message": "Store approved and registered successfully.",
            "store_id": new_store.id,
            "store_name": new_store.name,
        }

    except HTTPException:
        raise

    except Exception:
        db.rollback()
        raise HTTPException(
            status_code=500, detail="Failed to approve and register store."
        )


# ==========================================
# GET STORE LIST
# ==========================================
@router.get("/")
def get_stores(
    # Also the store picker of trip pages (dispatch, edit trip, manual entries).
    db: Session = Depends(get_db), current_admin=Depends(require_role_or_module(roles=["admin", "superadmin", "coordinator_admin", "coordinator"], module_key=["customers.customers", "trip_management.trip_assignment", "trip_management.trip_dashboard", "trip_management.trips"]))
):
    stores = db.query(Store).order_by(Store.name.asc()).all()
    return [build_store_response(store) for store in stores]


# ==========================================
# CREATE STORE
# ==========================================
# Add trip_rate_profile_id to your StoreCreateRequest / StoreUpdateRequest
# Pydantic schemas first, e.g.:
#
#   class StoreCreateRequest(BaseModel):
#       name: str
#       latitude: float
#       longitude: float
#       allowed_radius_meters: int
#       required_helper: int
#       trip_rate_profile_id: int          # NEW - replaces `profile` going forward
#       profile: Optional[str] = None      # LEGACY - kept optional for now


@router.post("/")
def create_store(
    payload: StoreCreateRequest,
    db: Session = Depends(get_db),
    current_admin=Depends(require_role_or_module(roles=["admin", "superadmin", "coordinator_admin"], module_key="customers.customers")),
):
    store_name = payload.name.strip()
    if not store_name:
        raise HTTPException(status_code=400, detail="Store name is required.")

    validate_store_payload(payload)

    existing_name = db.query(Store).filter(Store.name == store_name).first()
    if existing_name:
        raise HTTPException(status_code=400, detail="Store name already exists.")

    # NEW: resolve + validate the trip rate profile
    trip_rate_profile = (
        db.query(TripRateProfile)
        .filter(TripRateProfile.id == payload.trip_rate_profile_id)
        .filter(TripRateProfile.is_active.is_(True))
        .first()
    )

    if not trip_rate_profile:
        raise HTTPException(
            status_code=400, detail="Invalid or inactive trip rate profile."
        )

    is_pending_location = payload.latitude == 0 and payload.longitude == 0

    if not is_pending_location:
        existing_stores = db.query(Store).all()
        for store in existing_stores:
            if store.latitude == 0 and store.longitude == 0:
                continue

            distance = calculate_distance_meters(
                payload.latitude, payload.longitude, store.latitude, store.longitude
            )
            if distance <= store.allowed_radius_meters:
                raise HTTPException(
                    status_code=400,
                    detail="A store already exists near this location.",
                )

    new_store = Store(
        name=store_name,
        address=payload.address,
        outlet_number=payload.outlet_number,
        latitude=payload.latitude,
        longitude=payload.longitude,
        allowed_radius_meters=payload.allowed_radius_meters,
        required_helper=payload.required_helper,
        trip_rate_profile_id=trip_rate_profile.id,
        # LEGACY: keep `profile` in sync for now so old code paths
        # (and any lingering references) still work during rollout.
        profile=trip_rate_profile.code,
        is_hub=payload.is_hub,
        area=(payload.area or "").strip() or None,
        is_supplier=bool(payload.is_supplier or payload.supplier_id),
        is_customer=bool(payload.is_customer),
    )
    _ensure_customer_or_supplier(new_store)

    db.add(new_store)
    db.flush()
    sync_supplier_link(db, new_store, payload.supplier_id)
    db.commit()
    db.refresh(new_store)

    return build_store_response(new_store)

# admin store routes. It powers the Profile dropdown in the
# Add/Edit Store modal on the frontend.
 
@router.get("/trip-rate-profiles")
def get_trip_rate_profiles_for_admin(
    db: Session = Depends(get_db),
    current_admin=Depends(require_role_or_module(roles=["admin", "superadmin", "coordinator_admin"], module_key="customers.customers")),
):
    profiles = (
        db.query(TripRateProfile)
        .filter(TripRateProfile.is_active.is_(True))
        .order_by(TripRateProfile.profile_name.asc())
        .all()
    )
 
    return [
        {
            "id": profile.id,
            "code": profile.code,
            "profile_name": profile.profile_name,
            "helper_count": profile.helper_count,
        }
        for profile in profiles
    ]


# ==========================================
# BULK CREATE STORES
# ==========================================
@router.post("/bulk")
def bulk_create_stores(
    payload: BulkStoreCreateRequest,
    db: Session = Depends(get_db),
    current_admin=Depends(require_role_or_module(roles=["admin", "superadmin", "coordinator_admin"], module_key="customers.customers")),
):
    if not payload.stores:
        raise HTTPException(
            status_code=400,
            detail="No stores provided."
        )

    # Load active profiles once instead of querying for every store.
    profiles = (
        db.query(TripRateProfile)
        .filter(TripRateProfile.is_active.is_(True))
        .all()
    )

    profile_map = {
        profile.code.upper(): profile
        for profile in profiles
        if profile.code
    }

    created = []
    skipped = []
    failed = []

    # Keep track of names already processed in this request.
    processed_names = set()

    for item in payload.stores:
        store_name = item.name.strip()
        service_code = item.profile.strip().upper()

        # --------------------------------------
        # Validate name
        # --------------------------------------
        if not store_name:
            failed.append({
                "name": item.name,
                "reason": "Store name is required."
            })
            continue

        normalized_name = store_name.lower()

        # --------------------------------------
        # Duplicate inside uploaded JSON
        # --------------------------------------
        if normalized_name in processed_names:
            skipped.append({
                "name": store_name,
                "reason": "Duplicate store in import."
            })
            continue

        processed_names.add(normalized_name)

        # --------------------------------------
        # Temporary rule: DS -> DP
        # --------------------------------------
        if service_code == "DS":
            service_code = "DP"

        # --------------------------------------
        # Find trip rate profile by code
        # --------------------------------------
        trip_rate_profile = profile_map.get(service_code)

        if not trip_rate_profile:
            failed.append({
                "name": store_name,
                "profile": service_code,
                "reason": "Invalid or inactive trip rate profile."
            })
            continue

        # --------------------------------------
        # Check existing store
        # --------------------------------------
        existing_store = (
            db.query(Store)
            .filter(Store.name == store_name)
            .first()
        )

        if existing_store:
            skipped.append({
                "name": store_name,
                "reason": "Store already exists."
            })
            continue

        # --------------------------------------
        # Create pending-location store
        # --------------------------------------
        new_store = Store(
            name=store_name,

            # Pending coordinates
            latitude=0,
            longitude=0,

            allowed_radius_meters=100,

            # Take helper requirement from rate profile
            required_helper=trip_rate_profile.helper_count or 0,

            trip_rate_profile_id=trip_rate_profile.id,

            # Legacy field
            profile=trip_rate_profile.code,
        )

        db.add(new_store)

        created.append({
            "name": store_name,
            "profile": trip_rate_profile.code,
            "trip_rate_profile_id": trip_rate_profile.id,
            "required_helper": trip_rate_profile.helper_count or 0,
        })

    try:
        db.commit()

    except Exception:
        db.rollback()

        raise HTTPException(
            status_code=500,
            detail="Bulk store import failed. No stores were committed."
        )

    return {
        "message": "Bulk store import completed.",
        "total_received": len(payload.stores),
        "created_count": len(created),
        "skipped_count": len(skipped),
        "failed_count": len(failed),
        "created": created,
        "skipped": skipped,
        "failed": failed,
    }

# Apply the same pattern to update_store: resolve trip_rate_profile_id the
# same way, set both trip_rate_profile_id and the legacy profile field
# together so they never drift apart during the transition period.
# ==========================================
# GET STORE DETAIL
# ==========================================
@router.get("/{store_id}")
def get_store(
    store_id: int,
    db: Session = Depends(get_db),
    current_admin=Depends(require_role_or_module(roles=["admin", "superadmin", "coordinator_admin"], module_key="customers.customers")),
):
    store = db.query(Store).filter(Store.id == store_id).first()

    if not store:
        raise HTTPException(status_code=404, detail="Store not found.")

    return build_store_response(store)


# ==========================================
# UPDATE STORE
# ==========================================
@router.patch("/{store_id}")
def update_store(
    store_id: int,
    payload: StoreUpdateRequest,
    db: Session = Depends(get_db),
    current_admin=Depends(require_role_or_module(roles=["admin", "superadmin", "coordinator_admin"], module_key="customers.customers")),
):
    store = db.query(Store).filter(Store.id == store_id).first()

    if not store:
        raise HTTPException(status_code=404, detail="Store not found.")

    if payload.name is not None:
        name = payload.name.strip()
        if not name:
            raise HTTPException(status_code=400, detail="Store name is required.")

        existing_name = (
            db.query(Store)
            .filter(Store.name == name, Store.id != store_id)
            .first()
        )
        if existing_name:
            raise HTTPException(status_code=400, detail="Store name already exists.")

        store.name = name

    if payload.address is not None:
        store.address = payload.address
    if payload.outlet_number is not None:
        store.outlet_number = payload.outlet_number

    # A coordinate change by hand is logged in Location history.
    new_lat = payload.latitude if payload.latitude is not None else store.latitude
    new_long = payload.longitude if payload.longitude is not None else store.longitude
    if (new_lat, new_long) != (store.latitude, store.longitude) and not (new_lat == 0 and new_long == 0):
        from app.services.store_location import set_location

        set_location(db, store, new_lat, new_long, "MANUAL", user=current_admin)
    else:
        store.latitude = new_lat
        store.longitude = new_long
    if payload.allowed_radius_meters is not None:
        if payload.allowed_radius_meters <= 0:
            raise HTTPException(
                status_code=400, detail="Allowed radius must be greater than zero."
            )
        store.allowed_radius_meters = payload.allowed_radius_meters
    if payload.required_helper is not None:
        if payload.required_helper < 0:
            raise HTTPException(
                status_code=400, detail="Required helper must be zero or greater."
            )
        store.required_helper = payload.required_helper

    if payload.trip_rate_profile_id is not None:
        profile = (
            db.query(TripRateProfile)
            .filter(
                TripRateProfile.id == payload.trip_rate_profile_id,
                TripRateProfile.is_active.is_(True),
            )
            .first()
        )

        if not profile:
            raise HTTPException(
                status_code=400, detail="Invalid or inactive trip rate profile."
            )

        store.trip_rate_profile_id = profile.id
        # LEGACY: keep `profile` in sync for now, same as create_store,
        # until the column is fully removed.
        store.profile = profile.code

    if payload.is_hub is not None:
        store.is_hub = payload.is_hub

    if payload.area is not None:
        store.area = payload.area.strip() or None

    if payload.is_customer is not None:
        store.is_customer = payload.is_customer
    if payload.is_supplier is not None and payload.is_supplier != bool(store.is_supplier):
        store.is_supplier = payload.is_supplier
        sync_supplier_link(db, store)
    _ensure_customer_or_supplier(store)

    db.commit()
    db.refresh(store)

    return build_store_response(store)


# ==========================================
# STORE PHOTO (a picture of the actual physical store)
# ==========================================
@router.post("/{store_id}/photo")
def upload_store_photo(
    store_id: int,
    photo: UploadFile = File(...),
    db: Session = Depends(get_db),
    current_admin=Depends(require_role_or_module(roles=["admin", "superadmin", "coordinator_admin"], module_key="customers.customers")),
):
    store = db.query(Store).filter(Store.id == store_id).first()
    if not store:
        raise HTTPException(status_code=404, detail="Store not found.")

    if photo.content_type not in ALLOWED_STORE_PHOTO_CONTENT_TYPES:
        raise HTTPException(
            status_code=400, detail="Photo must be a PNG, JPEG, or WEBP image."
        )

    store.photo_url = FileService().upload_store_photo(photo, store.id)
    db.commit()
    db.refresh(store)

    return build_store_response(store)


@router.delete("/{store_id}/photo")
def remove_store_photo(
    store_id: int,
    db: Session = Depends(get_db),
    current_admin=Depends(require_role_or_module(roles=["admin", "superadmin", "coordinator_admin"], module_key="customers.customers")),
):
    store = db.query(Store).filter(Store.id == store_id).first()
    if not store:
        raise HTTPException(status_code=404, detail="Store not found.")

    store.photo_url = None
    db.commit()

    return build_store_response(store)


# =========================
# LOCATION HISTORY -- coordinate changes (from unloading GPS, accepted
# suggestions, edits), the recent unloading points and the measured spot
# (app/services/store_location.py).
# =========================
def _fmt(dt):
    from app.utils.timezone import utc_to_ph

    return utc_to_ph(dt).strftime("%Y-%m-%d %I:%M %p") if dt else None


def _location_payload(db: Session, store: Store) -> dict:
    from app.models.store_location_change import StoreLocationChange
    from app.services import store_location as sl

    changes = (
        db.query(StoreLocationChange)
        .filter(StoreLocationChange.store_id == store.id)
        .order_by(StoreLocationChange.created_at.desc())
        .all()
    )
    points = sl.recent_points(db, store.id)
    from app.models.trips import Trip as _Trip

    trip_ids = {c.trip_id for c in changes if c.trip_id}
    trip_codes = (
        dict(db.query(_Trip.id, _Trip.trip_code).filter(_Trip.id.in_(trip_ids)).all())
        if trip_ids
        else {}
    )
    return {
        "store_id": store.id,
        "name": store.name,
        "latitude": store.latitude if sl.has_location(store) else None,
        "longitude": store.longitude if sl.has_location(store) else None,
        "allowed_radius_meters": store.allowed_radius_meters,
        "rules": {
            "min_samples": sl.MIN_SAMPLES,
            "min_drivers": sl.MIN_DRIVERS,
            "cluster_radius_m": sl.CLUSTER_RADIUS_M,
            "max_accuracy_m": sl.MAX_ACCURACY_M,
        },
        "suggestion": sl.suggestion(db, store),
        "changes": [
            {
                "id": c.id,
                "at": _fmt(c.created_at),
                "source": c.source,
                "source_label": sl.SOURCE_LABELS.get(c.source, c.source),
                "old_latitude": c.old_latitude,
                "old_longitude": c.old_longitude,
                "new_latitude": c.new_latitude,
                "new_longitude": c.new_longitude,
                "distance_m": (
                    int(calculate_distance_meters(c.old_latitude, c.old_longitude, c.new_latitude, c.new_longitude))
                    if c.old_latitude is not None and c.old_longitude is not None
                    else None
                ),
                "sample_count": c.sample_count,
                "driver_count": c.driver_count,
                "note": c.note,
                "radius_m": c.radius_m,
                "trip_id": c.trip_id,
                "trip_code": trip_codes.get(c.trip_id),
                "driver_name": c.driver_name,
                "accuracy_m": c.accuracy_m,
                "changed_by": c.changed_by.username if c.changed_by else None,
            }
            for c in changes
        ],
        "points": [
            {
                **{k: p[k] for k in ("stop_id", "trip_id", "trip_code", "lat", "long", "accuracy_m", "driver_name")},
                "at": _fmt(p["at"]),
                "distance_m": (
                    int(calculate_distance_meters(p["lat"], p["long"], store.latitude, store.longitude))
                    if sl.has_location(store)
                    else None
                ),
                "usable": sl._usable(p),
            }
            for p in points
        ],
        # The spot before the last change (shown under the saved one).
        "previous": (
            {
                "latitude": changes[0].old_latitude,
                "longitude": changes[0].old_longitude,
                "at": _fmt(changes[0].created_at),
            }
            if changes and changes[0].old_latitude is not None
            else None
        ),
    }


@router.get("/{store_id}/location-history")
def get_store_location_history(
    store_id: int,
    db: Session = Depends(get_db),
    current_admin=Depends(require_role_or_module(roles=["admin", "superadmin", "coordinator_admin", "coordinator"], module_key="customers.customers")),
):
    store = db.query(Store).filter(Store.id == store_id).first()
    if not store:
        raise HTTPException(status_code=404, detail="Store not found.")
    return _location_payload(db, store)


class PickLocation(BaseModel):
    latitude: float
    longitude: float
    note: str | None = None


@router.post("/{store_id}/use-location")
def use_location_from_history(
    store_id: int,
    payload: PickLocation,
    db: Session = Depends(get_db),
    current_admin=Depends(require_role_or_module(roles=["admin", "superadmin", "coordinator_admin"], module_key="customers.customers")),
):
    """Trip manager: put an earlier spot back (from the changes or the
    unloading photos list)."""
    from app.services import store_location as sl

    store = db.query(Store).filter(Store.id == store_id).first()
    if not store:
        raise HTTPException(status_code=404, detail="Store not found.")
    if not (-90 <= payload.latitude <= 90 and -180 <= payload.longitude <= 180) or (
        payload.latitude == 0 and payload.longitude == 0
    ):
        raise HTTPException(status_code=400, detail="That isn't a valid location.")
    sl.set_location(
        db, store, payload.latitude, payload.longitude, "PICKED",
        user=current_admin, note=(payload.note or "").strip()[:500] or None,
    )
    db.commit()
    db.refresh(store)
    return _location_payload(db, store)


@router.post("/{store_id}/use-suggested-location")
def use_suggested_location(
    store_id: int,
    db: Session = Depends(get_db),
    current_admin=Depends(require_role_or_module(roles=["admin", "superadmin", "coordinator_admin"], module_key="customers.customers")),
):
    from app.services import store_location as sl

    store = db.query(Store).filter(Store.id == store_id).first()
    if not store:
        raise HTTPException(status_code=404, detail="Store not found.")
    suggested = sl.suggestion(db, store)
    if not suggested:
        raise HTTPException(status_code=400, detail="There's no suggested location for this store right now.")
    sl.set_location(
        db,
        store,
        suggested["lat"],
        suggested["long"],
        "SUGGESTION_ACCEPTED",
        user=current_admin,
        samples=suggested["samples"],
        drivers=suggested["drivers"],
    )
    db.commit()
    db.refresh(store)
    return _location_payload(db, store)
