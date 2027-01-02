from fastapi import APIRouter, Body, Depends, File, HTTPException, Form, UploadFile
from datetime import date, datetime
import json
import re
from sqlalchemy import func
from sqlalchemy.orm import Session, joinedload

from app.core.database import get_db

from app.core.dependencies import get_current_user, require_role_or_module
from pydantic import BaseModel
from app.models.user import User
from app.models.vehicle_unit import VehicleUnit
from app.models.truck_type import TruckType
from app.models.vehicle_or_history import VehicleUnitORHistory
from app.models.vehicle_unit_checklist import VehicleUnitChecklist
from app.models.trip_rate_rule import TripRateRule
from app.services.payroll_lock import latest_locked_end
from app.models.company import Company
from app.models.TripRate import TripRateProfile
from app.models.stores import Store
from app.models.customer import Customer
from app.models.supplier import Supplier
from app.models.vehicle_maintenance import VehicleMaintenance
from app.services.file_service import FileService
from app.utils.response import api_response
from app.models.user import UserRole
from app.services.vehicle_assignment import open_repair, repair_info
from app.services.trip_rates import (
    ONE_HELPER_FIELDS,
    category_rate_changes,
    category_rates,
    load_rules,
)
from zoneinfo import ZoneInfo
from app.utils.user_display import display_name

from app.services import fleet_status

ALLOWED_CR_OR_CONTENT_TYPES = {
    "image/png",
    "image/jpeg",
    "image/webp",
    "application/pdf",
}


def _parse_expiration_date(value: str | None) -> date | None:
    if not value:
        return None
    try:
        return datetime.strptime(value, "%Y-%m-%d").date()
    except ValueError:
        raise HTTPException(
            status_code=400,
            detail=f"Invalid expiration date: {value}. Use YYYY-MM-DD.",
        )

router = APIRouter(
    prefix="/trip-maintenance",
    tags=["Trip Maintenance"],
)


# VEHICLE UNITS
def _unit_extras(db: Session, unit) -> dict:
    """Assigned driver and repair status (Vehicle List, Trip Assignment)."""
    driver = unit.assigned_driver
    return {
        "assigned_driver_id": unit.assigned_driver_id,
        "assigned_driver_name": display_name(driver) if driver else None,
        "is_available": bool(unit.is_available),
        "in_repair": repair_info(open_repair(db, unit.id)),
        # Fleet status: available / assigned / in transit / breakdown /
        # maintenance / hold / retired (app/services/fleet_status.py).
        **fleet_status.unit_statuses(db, [unit])[unit.id],
    }


# =========================
# FLEET STATUS / TRUCK AVAILABILITY / UTILIZATION
# =========================
_require_fleet_editor = require_role_or_module(
    roles=["superadmin", "coordinator_admin"], module_key="fleet_management.vehicle_list"
)


class FleetStatusPayload(BaseModel):
    status: str
    reason: str | None = None
    # Expected back in service, "YYYY-MM-DD" (optional).
    until: str | None = None


@router.put("/vehicle-units/{unit_id}/status")
def set_vehicle_unit_status(
    unit_id: int,
    payload: FleetStatusPayload,
    db: Session = Depends(get_db),
    current_user: User = Depends(_require_fleet_editor),
):
    """Fleet sets a unit to Available, Breakdown, Maintenance, Hold or
    Retired (Assigned / In transit come from its trips)."""
    unit = db.query(VehicleUnit).filter(VehicleUnit.id == unit_id).first()
    if not unit:
        raise HTTPException(status_code=404, detail="Vehicle unit not found.")
    fleet_status.set_status(
        db, unit, payload.status, payload.reason,
        _parse_expiration_date(payload.until), current_user.id,
    )
    db.commit()
    return {
        "message": f"{unit.plate_number or unit.unit_code} is now {fleet_status._BY_KEY[payload.status]['label']}.",
        **fleet_status.unit_statuses(db, [unit])[unit.id],
    }


@router.get("/fleet-board")
def get_fleet_board(
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Truck availability for Trip Dispatch: counts per group and every
    unit with its status (retired units only counted). Someone limited to
    CDC / CPDC doesn't see trucks out on other trips, nor the names of
    other drivers; free trucks are shared, so those stay listed."""
    from app.services.hub_scope import allowed_trip_groups, in_groups, visible_trip_ids

    allowed = allowed_trip_groups(db, current_user)
    units = (
        db.query(VehicleUnit)
        .options(joinedload(VehicleUnit.truck_type), joinedload(VehicleUnit.assigned_driver))
        .order_by(VehicleUnit.unit_code.asc())
        .all()
    )
    statuses = fleet_status.unit_statuses(db, units)
    if allowed is not None:
        seen = visible_trip_ids(db, [s["trip_id"] for s in statuses.values()], allowed)
        for st in statuses.values():
            st["other_trip"] = bool(st["trip_id"]) and st["trip_id"] not in seen
        units = [
            u
            for u in units
            if not (statuses[u.id]["other_trip"] and statuses[u.id]["status_group"] == "in_use")
        ]
        # A truck in the motorpool stays, without the other group's trip.
        for st in statuses.values():
            if st.pop("other_trip"):
                st.update(trip_id=None, trip_code=None, trip_driver_name=None, trip_ticket=None)
    counts = {g["key"]: 0 for g in fleet_status.GROUPS}
    status_counts = {s["key"]: 0 for s in fleet_status.STATUSES}
    rows = []
    for unit in units:
        st = statuses[unit.id]
        counts[st["status_group"]] += 1
        status_counts[st["status"]] += 1
        if st["status"] == "retired":
            continue
        rows.append({
            "id": unit.id,
            "unit_code": unit.unit_code,
            "plate_number": unit.plate_number,
            "truck_type": unit.truck_type.name if unit.truck_type else None,
            "truck_type_id": unit.truck_type_id,
            "assigned_driver_name": (
                display_name(unit.assigned_driver)
                if unit.assigned_driver and in_groups(unit.assigned_driver.employee, allowed)
                else None
            ),
            **st,
        })
    return {
        "groups": fleet_status.GROUPS,
        "statuses": fleet_status.STATUSES,
        "counts": counts,
        "status_counts": status_counts,
        "units": rows,
    }


@router.get("/utilization")
def get_truck_utilization(
    date_from: str,
    date_to: str,
    db: Session = Depends(get_db),
    current_user: User = Depends(
        require_role_or_module(
            roles=["superadmin", "coordinator_admin"],
            module_key="fleet_management.vehicle_list",
        )
    ),
):
    """Truck Utilization report (Fleet Management)."""
    start = _parse_expiration_date(date_from)
    end = _parse_expiration_date(date_to)
    if not start or not end or end < start:
        raise HTTPException(status_code=400, detail="Pick a valid period.")
    if (end - start).days > 366:
        raise HTTPException(status_code=400, detail="Pick a period of one year or less.")
    return fleet_status.utilization(db, start, end)


_UTIL_SETTINGS_MODULE = "fleet_management.utilization_settings"


@router.get("/utilization-settings")
def get_utilization_settings(
    db: Session = Depends(get_db),
    current_user: User = Depends(
        require_role_or_module(
            roles=["superadmin", "coordinator_admin"],
            module_key=["fleet_management.vehicle_list", _UTIL_SETTINGS_MODULE],
        )
    ),
):
    """Fleet Management -> Utilization Settings: the report's base days."""
    return fleet_status.utilization_settings(db)


class UtilizationSettingsPayload(BaseModel):
    base_days: float
    partial_month: str = "full"


@router.put("/utilization-settings")
def save_utilization_settings(
    payload: UtilizationSettingsPayload,
    db: Session = Depends(get_db),
    current_user: User = Depends(
        require_role_or_module(roles=["superadmin"], module_key=_UTIL_SETTINGS_MODULE)
    ),
):
    from app.core.dependencies import has_editable_grant

    role = current_user.role.value if hasattr(current_user.role, "value") else current_user.role
    if role != "superadmin" and not has_editable_grant(db, current_user, [_UTIL_SETTINGS_MODULE]):
        raise HTTPException(status_code=403, detail="You can view these settings but not change them.")
    saved = fleet_status.save_utilization_settings(db, payload.base_days, payload.partial_month)
    db.commit()
    return saved


@router.get("/fuel-consumption")
def get_fuel_consumption(
    date_from: date,
    date_to: date,
    group: str = "month",
    db: Session = Depends(get_db),
    current_user: User = Depends(
        require_role_or_module(roles=["superadmin"], module_key="fleet_management.fuel_consumption")
    ),
):
    """Fleet Management -> Fuel Consumption: km/L per vehicle type and per
    vehicle, by week or month (app/services/fuel_consumption.py). Only
    superadmin and people with Fuel Consumption ticked on the Org Chart."""
    from app.services import fuel_consumption

    if date_to < date_from:
        raise HTTPException(status_code=400, detail="The end date is before the start date.")
    if (date_to - date_from).days > 400:
        raise HTTPException(status_code=400, detail="Pick at most about a year.")
    return fuel_consumption.report(db, date_from, date_to, group)


@router.get("/vehicle-units/drivers")
def get_unit_drivers(
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Drivers for the Vehicle List's Assigned driver picker, with the
    unit each one has now."""
    units = {
        u.assigned_driver_id: u
        for u in db.query(VehicleUnit).filter(VehicleUnit.assigned_driver_id.isnot(None))
    }
    drivers = (
        db.query(User)
        .filter(User.role == UserRole.DRIVER, User.is_active.is_(True))
        .order_by(User.username)
        .all()
    )
    return api_response(
        [
            {
                "id": d.id,
                "name": display_name(d),
                "username": d.username,
                "unit_id": units[d.id].id if d.id in units else None,
                "unit_label": (
                    units[d.id].plate_number or units[d.id].unit_code
                    if d.id in units
                    else None
                ),
            }
            for d in drivers
        ]
    )


@router.put("/vehicle-units/{unit_id}/assigned-driver")
def set_unit_driver(
    unit_id: int,
    driver_id: int | None = Body(None, embed=True),
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """One driver per unit and one unit per driver: giving a driver this
    unit takes them off the unit they had."""
    unit = db.query(VehicleUnit).filter(VehicleUnit.id == unit_id).first()
    if not unit:
        raise HTTPException(status_code=404, detail="Vehicle unit not found")
    moved_from = None
    if driver_id:
        driver = (
            db.query(User)
            .filter(User.id == driver_id, User.role == UserRole.DRIVER)
            .first()
        )
        if not driver:
            raise HTTPException(status_code=400, detail="Pick a driver.")
        previous = (
            db.query(VehicleUnit)
            .filter(VehicleUnit.assigned_driver_id == driver_id, VehicleUnit.id != unit_id)
            .first()
        )
        if previous:
            previous.assigned_driver_id = None
            moved_from = previous.plate_number or previous.unit_code
            db.flush()
    unit.assigned_driver_id = driver_id or None
    unit.updated_by = current_user.id
    db.commit()
    db.refresh(unit)
    return api_response(
        {
            "message": "Assigned driver saved.",
            "moved_from": moved_from,
            **_unit_extras(db, unit),
        }
    )


@router.get("/vehicle-units")
def get_vehicle_units(
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    units = (
        db.query(VehicleUnit)
        .options(joinedload(VehicleUnit.truck_type), joinedload(VehicleUnit.company))
        .order_by(VehicleUnit.plate_number.asc())
        .all()
    )

    response = [
        {
            "id": unit.id,
            "unit_code": unit.unit_code,
            "plate_number": unit.plate_number,
            "description": unit.description,
            "is_active": unit.is_active,
            "cr_number": unit.cr_number,
            "cr_document_url": unit.cr_document_url,
            "cr_expiration_date": unit.cr_expiration_date,
            "or_number": unit.or_number,
            "or_document_url": unit.or_document_url,
            "or_expiration_date": unit.or_expiration_date,
            "truck_type_id": unit.truck_type_id,
            "truck_type_name": unit.truck_type.name if unit.truck_type else None,
            "truck_type_size": unit.truck_type.size if unit.truck_type else None,
            **_company_fields(unit, current_user),
            **_unit_extras(db, unit),
        }
        for unit in units
    ]

    return api_response(response)


def _is_superadmin(user: User) -> bool:
    return getattr(user.role, "value", user.role) == "superadmin"


def _company_fields(unit: VehicleUnit, user: User) -> dict:
    """The unit's company -- superadmin only (left out for everyone else)."""
    if not _is_superadmin(user):
        return {}
    return {
        "company_id": unit.company_id,
        "company_name": unit.company.name if unit.company else None,
    }


def _company_id(db: Session, value: str | None, user: User):
    """Parses the form's company_id: (True, id or None) when the
    superadmin sent one, (False, None) to leave it unchanged."""
    if value is None or not _is_superadmin(user):
        return False, None
    if value.strip() == "":
        return True, None
    try:
        company = db.query(Company).filter(Company.id == int(value)).first()
    except ValueError:
        company = None
    if not company:
        raise HTTPException(status_code=400, detail="Invalid company.")
    return True, company.id


@router.get("/vehicle-units/active")
def get_active_vehicle_units(
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    units = (
        db.query(VehicleUnit)
        .options(joinedload(VehicleUnit.truck_type))
        .filter(VehicleUnit.is_active.is_(True), VehicleUnit.is_available.is_(True))
        .order_by(VehicleUnit.unit_code.asc())
        .all()
    )

    response = [
        {
            "id": unit.id,
            "unit_code": unit.unit_code,
            "plate_number": unit.plate_number,
            "description": unit.description,
            "cr_number": unit.cr_number,
            "cr_document_url": unit.cr_document_url,
            "cr_expiration_date": unit.cr_expiration_date,
            "or_number": unit.or_number,
            "or_document_url": unit.or_document_url,
            "or_expiration_date": unit.or_expiration_date,
            "truck_type_id": unit.truck_type_id,
            "truck_type_name": unit.truck_type.name if unit.truck_type else None,
            "truck_type_size": unit.truck_type.size if unit.truck_type else None,
            **_unit_extras(db, unit),
        }
        for unit in units
    ]

    return api_response(response)


@router.post("/vehicle-units")
def create_vehicle_unit(
    unit_code: str = Form(None),
    plate_number: str = Form(...),
    description: str = Form(None),
    truck_type_id: int = Form(None),
    company_id: str = Form(None),
    cr_number: str = Form(None),
    cr_expiration_date: str = Form(None),
    cr_document: UploadFile = File(None),
    or_number: str = Form(None),
    or_expiration_date: str = Form(None),
    or_document: UploadFile = File(None),
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    _, new_company_id = _company_id(db, company_id, current_user)
    if truck_type_id is not None:
        truck_type = (
            db.query(TruckType)
            .filter(TruckType.id == truck_type_id, TruckType.is_active.is_(True))
            .first()
        )
        if not truck_type:
            raise HTTPException(status_code=400, detail="Invalid vehicle type.")

    existing_plate = (
        db.query(VehicleUnit).filter(VehicleUnit.plate_number == plate_number).first()
    )

    if existing_plate:
        raise HTTPException(
            status_code=400,
            detail="Plate number already exists",
        )

    if unit_code:
        existing_unit_code = (
            db.query(VehicleUnit).filter(VehicleUnit.unit_code == unit_code).first()
        )

        if existing_unit_code:
            raise HTTPException(
                status_code=400,
                detail="Unit code already exists",
            )

    if cr_document and cr_document.content_type not in ALLOWED_CR_OR_CONTENT_TYPES:
        raise HTTPException(
            status_code=400,
            detail="CR document must be a PNG, JPEG, WEBP image, or PDF.",
        )

    if or_document and or_document.content_type not in ALLOWED_CR_OR_CONTENT_TYPES:
        raise HTTPException(
            status_code=400,
            detail="OR document must be a PNG, JPEG, WEBP image, or PDF.",
        )

    vehicle_unit = VehicleUnit(
        unit_code=unit_code,
        plate_number=plate_number,
        description=description,
        truck_type_id=truck_type_id,
        company_id=new_company_id,
        cr_number=cr_number,
        cr_expiration_date=_parse_expiration_date(cr_expiration_date),
        or_number=or_number,
        or_expiration_date=_parse_expiration_date(or_expiration_date),
        created_by=current_user.id,
    )

    db.add(vehicle_unit)
    db.commit()
    db.refresh(vehicle_unit)

    if cr_document or or_document:
        if cr_document:
            vehicle_unit.cr_document_url = FileService().upload_vehicle_cr(
                cr_document, vehicle_unit.id
            )
        if or_document:
            vehicle_unit.or_document_url = FileService().upload_vehicle_or(
                or_document, vehicle_unit.id
            )
        db.commit()

    return api_response(
        {
            "message": "Vehicle unit created successfully",
            "id": vehicle_unit.id,
        }
    )


@router.patch("/vehicle-units/{unit_id}")
def update_vehicle_unit(
    unit_id: int,
    unit_code: str = Form(None),
    plate_number: str = Form(None),
    description: str = Form(None),
    is_active: bool = Form(None),
    truck_type_id: str = Form(None),
    company_id: str = Form(None),
    cr_number: str = Form(None),
    cr_expiration_date: str = Form(None),
    cr_document: UploadFile = File(None),
    or_number: str = Form(None),
    or_expiration_date: str = Form(None),
    or_document: UploadFile = File(None),
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    vehicle_unit = db.query(VehicleUnit).filter(VehicleUnit.id == unit_id).first()

    if not vehicle_unit:
        raise HTTPException(
            status_code=404,
            detail="Vehicle unit not found",
        )

    if unit_code is not None:
        existing_unit_code = (
            db.query(VehicleUnit)
            .filter(
                VehicleUnit.unit_code == unit_code,
                VehicleUnit.id != unit_id,
            )
            .first()
        )

        if existing_unit_code:
            raise HTTPException(
                status_code=400,
                detail="Unit code already exists",
            )

        vehicle_unit.unit_code = unit_code

    if plate_number is not None:
        existing_plate = (
            db.query(VehicleUnit)
            .filter(
                VehicleUnit.plate_number == plate_number,
                VehicleUnit.id != unit_id,
            )
            .first()
        )

        if existing_plate:
            raise HTTPException(
                status_code=400,
                detail="Plate number already exists",
            )

        vehicle_unit.plate_number = plate_number

    if description is not None:
        vehicle_unit.description = description

    if is_active is not None:
        vehicle_unit.is_active = is_active

    if truck_type_id is not None:
        if truck_type_id.strip() == "":
            vehicle_unit.truck_type_id = None
        else:
            truck_type = (
                db.query(TruckType)
                .filter(
                    TruckType.id == int(truck_type_id),
                    TruckType.is_active.is_(True),
                )
                .first()
            )
            if not truck_type:
                raise HTTPException(status_code=400, detail="Invalid vehicle type.")
            vehicle_unit.truck_type_id = truck_type.id

    company_sent, new_company_id = _company_id(db, company_id, current_user)
    if company_sent:
        vehicle_unit.company_id = new_company_id

    if cr_number is not None:
        vehicle_unit.cr_number = cr_number

    if cr_expiration_date is not None:
        vehicle_unit.cr_expiration_date = _parse_expiration_date(
            cr_expiration_date
        )

    if cr_document:
        if cr_document.content_type not in ALLOWED_CR_OR_CONTENT_TYPES:
            raise HTTPException(
                status_code=400,
                detail="CR document must be a PNG, JPEG, WEBP image, or PDF.",
            )
        vehicle_unit.cr_document_url = FileService().upload_vehicle_cr(
            cr_document, vehicle_unit.id
        )

    if or_document and or_document.content_type not in ALLOWED_CR_OR_CONTENT_TYPES:
        raise HTTPException(
            status_code=400,
            detail="OR document must be a PNG, JPEG, WEBP image, or PDF.",
        )

    touches_or = (
        or_number is not None or or_expiration_date is not None or or_document
    )
    has_existing_or = bool(
        vehicle_unit.or_number
        or vehicle_unit.or_document_url
        or vehicle_unit.or_expiration_date
    )

    # A renewal -- snapshot the OR as it stood right before this update
    # overwrites it, so the Vehicle List can show "previous OR number(s)"
    # instead of losing the old one. Only when there's something to
    # preserve (not the first time an OR is ever entered).
    if touches_or and has_existing_or:
        db.add(
            VehicleUnitORHistory(
                vehicle_unit_id=vehicle_unit.id,
                or_number=vehicle_unit.or_number,
                or_document_url=vehicle_unit.or_document_url,
                or_expiration_date=vehicle_unit.or_expiration_date,
                replaced_at=datetime.utcnow(),
                replaced_by=current_user.id,
            )
        )

    if or_number is not None:
        vehicle_unit.or_number = or_number

    if or_expiration_date is not None:
        vehicle_unit.or_expiration_date = _parse_expiration_date(
            or_expiration_date
        )

    if or_document:
        vehicle_unit.or_document_url = FileService().upload_vehicle_or(
            or_document, vehicle_unit.id
        )

    vehicle_unit.updated_by = current_user.id
    vehicle_unit.updated_at = datetime.utcnow()

    db.commit()
    db.refresh(vehicle_unit)

    return api_response({"message": "Vehicle unit updated successfully"})


@router.get("/vehicle-units/{unit_id}/or-history")
def get_vehicle_or_history(
    unit_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Every previous OR (Official Receipt) this vehicle unit has had,
    newest first -- each row is a snapshot taken right before that OR
    was overwritten by a renewal. See VehicleUnitORHistory."""
    vehicle_unit = db.query(VehicleUnit).filter(VehicleUnit.id == unit_id).first()
    if not vehicle_unit:
        raise HTTPException(status_code=404, detail="Vehicle unit not found")

    history = (
        db.query(VehicleUnitORHistory)
        .filter(VehicleUnitORHistory.vehicle_unit_id == unit_id)
        .order_by(VehicleUnitORHistory.replaced_at.desc())
        .all()
    )

    return [
        {
            "id": row.id,
            "or_number": row.or_number,
            "or_document_url": row.or_document_url,
            "or_expiration_date": row.or_expiration_date,
            "replaced_at": row.replaced_at,
        }
        for row in history
    ]


@router.post("/vehicle-documents/read-number")
async def read_vehicle_document_number(
    doc_type: str = Form(...),
    file: UploadFile = File(...),
    current_user: User = Depends(get_current_user),
):
    """The OR / CR number read off an uploaded document (PDF text or OCR)
    -- the Add/Edit Vehicle Unit form fills it in for the user to check.
    Nothing is saved here."""
    from app.services.vehicle_document_ocr import extract_number

    if doc_type not in ("or", "cr"):
        raise HTTPException(status_code=400, detail="doc_type must be 'or' or 'cr'.")
    if file.content_type not in _CHECKLIST_FILE_TYPES:
        raise HTTPException(status_code=400, detail="Upload a PNG, JPEG, WEBP or PDF file.")
    data = await file.read()
    if not data:
        raise HTTPException(status_code=400, detail="The file is empty.")
    if len(data) > 15 * 1024 * 1024:
        raise HTTPException(status_code=400, detail="The file is too large to read (max 15 MB).")
    try:
        return extract_number(data, file.content_type, doc_type)
    except RuntimeError as exc:
        raise HTTPException(status_code=503, detail=str(exc))
    except Exception:
        raise HTTPException(status_code=422, detail="Couldn't read that document.")


@router.get("/vehicle-units/{unit_id}/checklist")
def get_vehicle_checklist(
    unit_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """The vehicle's compliance/documentation checklist (Documentation,
    Provisional Authority, Certificate of Public Convenience, Renewal,
    Grab, Vehicle Details, Loan Agency, LTMS). The section/item
    structure lives on the frontend (CHECKLIST_SCHEMA); this just
    returns whatever's been saved as one JSON object, or {} if nothing
    has been filled in yet."""
    vehicle_unit = db.query(VehicleUnit).filter(VehicleUnit.id == unit_id).first()
    if not vehicle_unit:
        raise HTTPException(status_code=404, detail="Vehicle unit not found")

    checklist = (
        db.query(VehicleUnitChecklist)
        .filter(VehicleUnitChecklist.vehicle_unit_id == unit_id)
        .first()
    )

    if not checklist or not checklist.data:
        return {}

    try:
        return json.loads(checklist.data)
    except Exception:
        return {}


@router.put("/vehicle-units/{unit_id}/checklist")
def save_vehicle_checklist(
    unit_id: int,
    payload: dict = Body(...),
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Overwrites the vehicle's checklist with the given JSON object --
    the frontend sends the whole thing each save (small enough, and
    avoids a partial-merge endpoint for what's really one form)."""
    vehicle_unit = db.query(VehicleUnit).filter(VehicleUnit.id == unit_id).first()
    if not vehicle_unit:
        raise HTTPException(status_code=404, detail="Vehicle unit not found")

    if not isinstance(payload, dict):
        raise HTTPException(status_code=400, detail="Checklist data must be an object.")

    checklist = (
        db.query(VehicleUnitChecklist)
        .filter(VehicleUnitChecklist.vehicle_unit_id == unit_id)
        .first()
    )

    if not checklist:
        checklist = VehicleUnitChecklist(vehicle_unit_id=unit_id)
        db.add(checklist)

    # Uploaded files are only changed by the checklist-files endpoints
    # below -- keep what's stored, whatever the form sent.
    stored = _checklist_data(checklist)
    for key, section in payload.items():
        if isinstance(section, dict):
            section.pop("files", None)
    for key, section in stored.items():
        files = section.get("files") if isinstance(section, dict) else None
        if files:
            target = payload.setdefault(key, {"checked": False, "items": {}})
            if isinstance(target, dict):
                target["files"] = files

    checklist.data = json.dumps(payload)
    checklist.updated_by = current_user.id
    checklist.updated_at = datetime.utcnow()

    db.commit()

    return api_response({"message": "Checklist saved."})


# Checklist documents: a file per ticked checklist item (e.g. the Deed of
# Sale under Documentation), uploaded from the Edit Vehicle Unit form.
# Kept in the checklist JSON as
#   data[section]["files"][item] = {url, name, uploaded_at, uploaded_by}
# -- no table of its own. Unticking an item keeps its file (hidden).
_CHECKLIST_KEY = re.compile(r"^[a-z0-9_]{1,60}$")
_CHECKLIST_FILE_TYPES = {"image/png", "image/jpeg", "image/webp", "application/pdf"}


def _checklist_data(checklist) -> dict:
    if not checklist or not checklist.data:
        return {}
    try:
        data = json.loads(checklist.data)
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


def _checklist_for_files(db: Session, unit_id: int, section: str, item: str):
    if not db.query(VehicleUnit.id).filter(VehicleUnit.id == unit_id).first():
        raise HTTPException(status_code=404, detail="Vehicle unit not found")
    if not _CHECKLIST_KEY.match(section or "") or not _CHECKLIST_KEY.match(item or ""):
        raise HTTPException(status_code=400, detail="Unknown checklist item.")
    checklist = (
        db.query(VehicleUnitChecklist)
        .filter(VehicleUnitChecklist.vehicle_unit_id == unit_id)
        .first()
    )
    if not checklist:
        checklist = VehicleUnitChecklist(vehicle_unit_id=unit_id)
        db.add(checklist)
    return checklist


@router.post("/vehicle-units/{unit_id}/checklist-files")
def upload_checklist_file(
    unit_id: int,
    section: str = Form(...),
    item: str = Form(...),
    file: UploadFile = File(...),
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Uploads (or replaces) the file for one checklist item."""
    checklist = _checklist_for_files(db, unit_id, section, item)
    if file.content_type not in _CHECKLIST_FILE_TYPES:
        raise HTTPException(status_code=400, detail="Upload a PNG, JPEG, WEBP or PDF file.")

    url = FileService().upload(file, f"vehicles/{unit_id}/checklist/{section}/{item}")
    data = _checklist_data(checklist)
    sec = data.setdefault(section, {"checked": False, "items": {}})
    entry = {
        "url": url,
        "name": file.filename,
        "uploaded_at": datetime.utcnow().isoformat() + "+00:00",
        "uploaded_by": display_name(current_user) or current_user.username,
    }
    sec.setdefault("files", {})[item] = entry
    checklist.data = json.dumps(data)
    checklist.updated_by = current_user.id
    checklist.updated_at = datetime.utcnow()
    db.commit()
    return entry


@router.delete("/vehicle-units/{unit_id}/checklist-files")
def delete_checklist_file(
    unit_id: int,
    section: str,
    item: str,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Removes one checklist item's file."""
    checklist = _checklist_for_files(db, unit_id, section, item)
    data = _checklist_data(checklist)
    files = (data.get(section) or {}).get("files") or {}
    if item in files:
        del files[item]
        checklist.data = json.dumps(data)
        checklist.updated_by = current_user.id
        checklist.updated_at = datetime.utcnow()
        db.commit()
    return {"ok": True}


@router.delete("/vehicle-units/{unit_id}")
def delete_vehicle_unit(
    unit_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    vehicle_unit = db.query(VehicleUnit).filter(VehicleUnit.id == unit_id).first()

    if not vehicle_unit:
        raise HTTPException(
            status_code=404,
            detail="Vehicle unit not found",
        )

    vehicle_unit.is_active = False
    vehicle_unit.updated_by = current_user.id
    vehicle_unit.updated_at = datetime.utcnow()

    db.commit()

    return api_response({"message": "Vehicle unit deactivated"})


# TRIP PROFILE
@router.get("/rate-profiles")
def get_rate_profiles(
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    profiles = (
        db.query(TripRateProfile).order_by(TripRateProfile.profile_name.asc()).all()
    )
    # Stores set to each category -- archiving a category they use stops
    # new trips to them until the store is moved to another category.
    store_counts = dict(
        db.query(Store.trip_rate_profile_id, func.count(Store.id))
        .filter(Store.trip_rate_profile_id.isnot(None))
        .group_by(Store.trip_rate_profile_id)
        .all()
    )

    # Dated rate changes: what each category pays today, and what's set
    # to change (Trip Categories cards / edit).
    rules = load_rules(db)
    today = datetime.now(ZoneInfo("Asia/Manila")).date()
    response = [
        {
            "id": profile.id,
            "profile_name": profile.profile_name,
            "helper_count": profile.helper_count,
            # Base rates as stored: first = basic. What it pays today, with
            # the first-trip total, is in current_rates.
            "driver_first_trip_rate": float(profile.driver_first_trip_rate),
            "driver_allowance": float(profile.driver_allowance or 0),
            "driver_other": float(profile.driver_other or 0),
            "driver_next_trip_rate": float(profile.driver_next_trip_rate),
            "helper_first_trip_rate": float(profile.helper_first_trip_rate),
            "helper_next_trip_rate": float(profile.helper_next_trip_rate),
            "driver_next_other": float(profile.driver_next_other or 0),
            "helper_first_other": float(profile.helper_first_other or 0),
            "helper_next_other": float(profile.helper_next_other or 0),
            # 1-helper rates on a 2-helper category; None = normal rates.
            **{
                field: float(getattr(profile, field)) if getattr(profile, field) is not None else None
                for field in ONE_HELPER_FIELDS
            },
            "is_active": profile.is_active,
            # Succeeding trips that day pay this category's next rate.
            "carry_next_rate": bool(profile.carry_next_rate),
            "store_count": store_counts.get(profile.id, 0),
            "current_rates": category_rates(profile, rules, today),
            "rate_changes": category_rate_changes(profile, rules),
        }
        for profile in profiles
    ]

    return api_response(response)


@router.get("/rate-profiles/active")
def get_active_rate_profiles(
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    profiles = (
        db.query(TripRateProfile)
        .filter(TripRateProfile.is_active.is_(True))
        .order_by(TripRateProfile.profile_name.asc())
        .all()
    )

    response = [
        {
            "id": profile.id,
            "profile_name": profile.profile_name,
            "helper_count": profile.helper_count,
        }
        for profile in profiles
    ]

    return api_response(response)


@router.post("/rate-profiles")
def create_rate_profile(
    profile_name: str = Form(...),
    helper_count: int = Form(...),
    driver_first_trip_rate: float = Form(...),
    driver_next_trip_rate: float = Form(...),
    driver_allowance: float = Form(0),
    driver_other: float = Form(0),
    # Rates start on this date (trips before it pay 0): the category's base
    # rates stay 0 and a dated change holds them. Blank = base rates.
    effective_from: date = Form(None),
    helper_first_trip_rate: float = Form(...),
    helper_next_trip_rate: float = Form(...),
    driver_next_other: float = Form(0),
    helper_first_other: float = Form(0),
    helper_next_other: float = Form(0),
    # 2 helpers but only 1 goes: that helper's and the driver's rates.
    # Blank = normal rates.
    one_helper_first_trip_rate: float = Form(None),
    one_helper_first_other: float = Form(None),
    one_helper_next_trip_rate: float = Form(None),
    one_helper_next_other: float = Form(None),
    one_helper_driver_first_trip_rate: float = Form(None),
    one_helper_driver_allowance: float = Form(None),
    one_helper_driver_other: float = Form(None),
    one_helper_driver_next_trip_rate: float = Form(None),
    one_helper_driver_next_other: float = Form(None),
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    existing = (
        db.query(TripRateProfile)
        .filter(TripRateProfile.profile_name == profile_name)
        .first()
    )

    if existing:
        raise HTTPException(
            status_code=400,
            detail="Profile already exists",
        )

    rates = {
        "driver_first_trip_rate": driver_first_trip_rate,
        "driver_allowance": driver_allowance,
        "driver_other": driver_other,
        "driver_next_trip_rate": driver_next_trip_rate,
        "helper_first_trip_rate": helper_first_trip_rate,
        "helper_next_trip_rate": helper_next_trip_rate,
        "driver_next_other": driver_next_other,
        "helper_first_other": helper_first_other,
        "helper_next_other": helper_next_other,
        "one_helper_first_trip_rate": one_helper_first_trip_rate,
        "one_helper_first_other": one_helper_first_other,
        "one_helper_next_trip_rate": one_helper_next_trip_rate,
        "one_helper_next_other": one_helper_next_other,
        "one_helper_driver_first_trip_rate": one_helper_driver_first_trip_rate,
        "one_helper_driver_allowance": one_helper_driver_allowance,
        "one_helper_driver_other": one_helper_driver_other,
        "one_helper_driver_next_trip_rate": one_helper_driver_next_trip_rate,
        "one_helper_driver_next_other": one_helper_driver_next_other,
    }
    if any(value is not None and value < 0 for value in rates.values()):
        raise HTTPException(status_code=400, detail="Rates can't be negative.")
    dated = effective_from is not None and any(rates.values())

    if dated:
        locked_until = latest_locked_end(db)
        if locked_until and effective_from <= locked_until:
            raise HTTPException(
                status_code=409,
                detail=(
                    f"Payroll is locked up to {locked_until:%b %d, %Y}, so a rate in effect "
                    "on or before then can't be added. Pick a later effective date."
                ),
            )

    profile = TripRateProfile(
        profile_name=profile_name,
        helper_count=helper_count,
        # Dated: the base pays nothing (1-helper rates: not set).
        **(
            {field: None if field in ONE_HELPER_FIELDS else 0 for field in rates}
            if dated
            else rates
        ),
        created_by=current_user.id,
    )

    db.add(profile)
    if dated:
        db.flush()
        db.add(
            TripRateRule(
                trip_rate_profile_id=profile.id,
                **rates,
                effective_from=effective_from,
                notes="Set when the category was added",
                created_by=current_user.id,
            )
        )
    db.commit()
    db.refresh(profile)

    return api_response(
        {
            "message": "Rate profile created successfully",
            "id": profile.id,
        }
    )


@router.patch("/rate-profiles/{profile_id}")
def update_rate_profile(
    profile_id: int,
    profile_name: str = Form(None),
    helper_count: int = Form(None),
    driver_first_trip_rate: float = Form(None),
    driver_allowance: float = Form(None),
    driver_other: float = Form(None),
    driver_next_trip_rate: float = Form(None),
    helper_first_trip_rate: float = Form(None),
    helper_next_trip_rate: float = Form(None),
    driver_next_other: float = Form(None),
    helper_first_other: float = Form(None),
    helper_next_other: float = Form(None),
    one_helper_first_trip_rate: float = Form(None),
    one_helper_first_other: float = Form(None),
    one_helper_next_trip_rate: float = Form(None),
    one_helper_next_other: float = Form(None),
    one_helper_driver_first_trip_rate: float = Form(None),
    one_helper_driver_allowance: float = Form(None),
    one_helper_driver_other: float = Form(None),
    one_helper_driver_next_trip_rate: float = Form(None),
    one_helper_driver_next_other: float = Form(None),
    # Clear the 1-helper rates first (back to the normal rates);
    # any sent with it are then set.
    clear_one_helper: bool = Form(False),
    is_active: bool = Form(None),
    # When this is the day's first trip, succeeding trips pay its next rate.
    carry_next_rate: bool = Form(None),
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    profile = db.query(TripRateProfile).filter(TripRateProfile.id == profile_id).first()

    if not profile:
        raise HTTPException(
            status_code=404,
            detail="Profile not found",
        )

    if profile_name is not None:
        existing = (
            db.query(TripRateProfile)
            .filter(
                TripRateProfile.profile_name == profile_name,
                TripRateProfile.id != profile_id,
            )
            .first()
        )

        if existing:
            raise HTTPException(
                status_code=400,
                detail="Profile name already exists",
            )

        profile.profile_name = profile_name

    if helper_count is not None:
        profile.helper_count = helper_count

    if driver_first_trip_rate is not None:
        profile.driver_first_trip_rate = driver_first_trip_rate

    if driver_allowance is not None:
        profile.driver_allowance = driver_allowance

    if driver_other is not None:
        profile.driver_other = driver_other

    if driver_next_trip_rate is not None:
        profile.driver_next_trip_rate = driver_next_trip_rate

    if helper_first_trip_rate is not None:
        profile.helper_first_trip_rate = helper_first_trip_rate

    if helper_next_trip_rate is not None:
        profile.helper_next_trip_rate = helper_next_trip_rate

    if driver_next_other is not None:
        profile.driver_next_other = driver_next_other

    if helper_first_other is not None:
        profile.helper_first_other = helper_first_other

    if helper_next_other is not None:
        profile.helper_next_other = helper_next_other

    one_helper = {
        "one_helper_first_trip_rate": one_helper_first_trip_rate,
        "one_helper_first_other": one_helper_first_other,
        "one_helper_next_trip_rate": one_helper_next_trip_rate,
        "one_helper_next_other": one_helper_next_other,
        "one_helper_driver_first_trip_rate": one_helper_driver_first_trip_rate,
        "one_helper_driver_allowance": one_helper_driver_allowance,
        "one_helper_driver_other": one_helper_driver_other,
        "one_helper_driver_next_trip_rate": one_helper_driver_next_trip_rate,
        "one_helper_driver_next_other": one_helper_driver_next_other,
    }
    if any(value is not None and value < 0 for value in one_helper.values()):
        raise HTTPException(status_code=400, detail="Rates can't be negative.")
    if clear_one_helper:
        for field in ONE_HELPER_FIELDS:
            setattr(profile, field, None)
    for field, value in one_helper.items():
        if value is not None:
            setattr(profile, field, value)

    if is_active is not None:
        profile.is_active = is_active

    if carry_next_rate is not None:
        profile.carry_next_rate = carry_next_rate

    profile.updated_by = current_user.id
    profile.updated_at = datetime.utcnow()

    db.commit()
    db.refresh(profile)

    return api_response({"message": "Rate profile updated successfully"})


@router.delete("/rate-profiles/{profile_id}")
def delete_rate_profile(
    profile_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    profile = db.query(TripRateProfile).filter(TripRateProfile.id == profile_id).first()

    if not profile:
        raise HTTPException(
            status_code=404,
            detail="Profile not found",
        )

    profile.is_active = False
    profile.updated_by = current_user.id
    profile.updated_at = datetime.utcnow()

    db.commit()

    return api_response({"message": "Rate profile deactivated"})


# =========================================================
# FLEET MANAGEMENT -- CUSTOMERS
#
# Simple contact-card CRUD for now (name/contact/phone/email/address),
# not yet linked to Trip/Store -- expected to grow once the actual
# usage of a "customer" in the trip flow is decided.
# =========================================================
@router.get("/customers")
def get_customers(
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    customers = db.query(Customer).order_by(Customer.name.asc()).all()

    response = [
        {
            "id": customer.id,
            "name": customer.name,
            "contact_person": customer.contact_person,
            "phone": customer.phone,
            "email": customer.email,
            "address": customer.address,
            "is_active": customer.is_active,
        }
        for customer in customers
    ]

    return api_response(response)


@router.get("/customers/active")
def get_active_customers(
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    customers = (
        db.query(Customer)
        .filter(Customer.is_active.is_(True))
        .order_by(Customer.name.asc())
        .all()
    )

    response = [
        {"id": customer.id, "name": customer.name} for customer in customers
    ]

    return api_response(response)


@router.post("/customers")
def create_customer(
    name: str = Form(...),
    contact_person: str = Form(None),
    phone: str = Form(None),
    email: str = Form(None),
    address: str = Form(None),
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    customer = Customer(
        name=name,
        contact_person=contact_person,
        phone=phone,
        email=email,
        address=address,
        created_by=current_user.id,
    )

    db.add(customer)
    db.commit()
    db.refresh(customer)

    return api_response(
        {"message": "Customer created successfully", "id": customer.id}
    )


@router.patch("/customers/{customer_id}")
def update_customer(
    customer_id: int,
    name: str = Form(None),
    contact_person: str = Form(None),
    phone: str = Form(None),
    email: str = Form(None),
    address: str = Form(None),
    is_active: bool = Form(None),
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    customer = db.query(Customer).filter(Customer.id == customer_id).first()

    if not customer:
        raise HTTPException(status_code=404, detail="Customer not found")

    if name is not None:
        customer.name = name
    if contact_person is not None:
        customer.contact_person = contact_person
    if phone is not None:
        customer.phone = phone
    if email is not None:
        customer.email = email
    if address is not None:
        customer.address = address
    if is_active is not None:
        customer.is_active = is_active

    customer.updated_by = current_user.id
    customer.updated_at = datetime.utcnow()

    db.commit()
    db.refresh(customer)

    return api_response({"message": "Customer updated successfully"})


@router.delete("/customers/{customer_id}")
def delete_customer(
    customer_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    customer = db.query(Customer).filter(Customer.id == customer_id).first()

    if not customer:
        raise HTTPException(status_code=404, detail="Customer not found")

    customer.is_active = False
    customer.updated_by = current_user.id
    customer.updated_at = datetime.utcnow()

    db.commit()

    return api_response({"message": "Customer deactivated"})


# =========================================================
# FLEET MANAGEMENT -- SUPPLIERS
#
# Same simple contact-card CRUD shape as Customers above.
# =========================================================
SUPPLIER_TYPES = ("INDIVIDUAL", "COMPANY")
# Expense types a supplier is for (Finance). "Others" lets the user type one.
SUPPLIER_CATEGORIES = (
    "Fuel", "Repairs", "Tires", "Parts", "Freight", "Supplies",
    "Utilities", "Services", "Others",
)


def _parse_bool(value):
    if value is None or value == "":
        return None
    return str(value).strip().lower() in ("1", "true", "yes", "on")


def _clean_tin(value):
    """Digits only, shown as 000-000-000[-000]. None when blank."""
    digits = re.sub(r"\D", "", value or "")
    if not digits:
        return None
    if len(digits) not in (9, 12):
        raise HTTPException(status_code=400, detail="TIN must be 9 or 12 digits (e.g. 123-456-789-000).")
    return "-".join(digits[i:i + 3] for i in range(0, len(digits), 3))


def _check_supplier_finance(supplier_type, category, tin, vat_registered):
    """Type and category required; a company must say if it's VAT
    registered; VAT registered needs a TIN."""
    if supplier_type not in SUPPLIER_TYPES:
        raise HTTPException(status_code=400, detail="Pick the supplier type: Individual or Company.")
    if not (category or "").strip():
        raise HTTPException(status_code=400, detail="Pick the supplier category (expense type).")
    if supplier_type == "COMPANY" and vat_registered is None:
        raise HTTPException(status_code=400, detail="Say whether this company is VAT registered.")
    if vat_registered and not tin:
        raise HTTPException(status_code=400, detail="A VAT-registered supplier needs a TIN.")


def _supplier_row(supplier, locations):
    return {
        "id": supplier.id,
        "name": supplier.name,
        "contact_person": supplier.contact_person,
        "phone": supplier.phone,
        "email": supplier.email,
        "address": supplier.address,
        "supplier_type": supplier.supplier_type,
        "category": supplier.category,
        "tin": supplier.tin,
        "vat_registered": supplier.vat_registered,
        "is_active": supplier.is_active,
        # Its map location makes it a customer / trip start point too.
        "store_id": supplier.store_id,
        "location_name": locations.get(supplier.store_id),
    }


@router.get("/suppliers/options")
def get_supplier_options(current_user: User = Depends(get_current_user)):
    return api_response({"types": list(SUPPLIER_TYPES), "categories": list(SUPPLIER_CATEGORIES)})


@router.get("/suppliers")
def get_suppliers(
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    suppliers = db.query(Supplier).order_by(Supplier.name.asc()).all()
    locations = {
        s.id: s.name
        for s in db.query(Store).filter(
            Store.id.in_([x.store_id for x in suppliers if x.store_id] or [0])
        )
    }

    return api_response([_supplier_row(supplier, locations) for supplier in suppliers])


@router.get("/suppliers/active")
def get_active_suppliers(
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    suppliers = (
        db.query(Supplier)
        .filter(Supplier.is_active.is_(True))
        .order_by(Supplier.name.asc())
        .all()
    )

    response = [
        {
            "id": supplier.id,
            "name": supplier.name,
            "supplier_type": supplier.supplier_type,
            "category": supplier.category,
            "tin": supplier.tin,
            "vat_registered": supplier.vat_registered,
        }
        for supplier in suppliers
    ]

    return api_response(response)


@router.post("/suppliers")
def create_supplier(
    name: str = Form(...),
    contact_person: str = Form(None),
    phone: str = Form(None),
    email: str = Form(None),
    address: str = Form(None),
    supplier_type: str = Form(None),
    category: str = Form(None),
    tin: str = Form(None),
    vat_registered: str = Form(None),
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    supplier_type = (supplier_type or "").strip().upper() or None
    vat = _parse_bool(vat_registered)
    tin_value = _clean_tin(tin)
    _check_supplier_finance(supplier_type, category, tin_value, vat)
    supplier = Supplier(
        name=name,
        contact_person=contact_person,
        phone=phone,
        email=email,
        address=address,
        supplier_type=supplier_type,
        category=category.strip()[:60],
        tin=tin_value,
        vat_registered=bool(vat),
        created_by=current_user.id,
    )

    db.add(supplier)
    db.commit()
    db.refresh(supplier)

    return api_response(
        {"message": "Supplier created successfully", "id": supplier.id}
    )


@router.patch("/suppliers/{supplier_id}")
def update_supplier(
    supplier_id: int,
    name: str = Form(None),
    contact_person: str = Form(None),
    phone: str = Form(None),
    email: str = Form(None),
    address: str = Form(None),
    is_active: bool = Form(None),
    supplier_type: str = Form(None),
    category: str = Form(None),
    tin: str = Form(None),
    vat_registered: str = Form(None),
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    supplier = db.query(Supplier).filter(Supplier.id == supplier_id).first()

    if not supplier:
        raise HTTPException(status_code=404, detail="Supplier not found")

    # Finance fields: checked together whenever any of them is sent
    # (a status-only change leaves them alone).
    if any(v is not None for v in (supplier_type, category, tin, vat_registered)):
        new_type = (supplier_type or "").strip().upper() or None if supplier_type is not None else supplier.supplier_type
        new_category = category.strip()[:60] if category is not None else supplier.category
        new_tin = _clean_tin(tin) if tin is not None else supplier.tin
        new_vat = _parse_bool(vat_registered) if vat_registered is not None else supplier.vat_registered
        _check_supplier_finance(new_type, new_category, new_tin, new_vat)
        supplier.supplier_type = new_type
        supplier.category = new_category
        supplier.tin = new_tin
        supplier.vat_registered = bool(new_vat)

    if name is not None:
        supplier.name = name
    if contact_person is not None:
        supplier.contact_person = contact_person
    if phone is not None:
        supplier.phone = phone
    if email is not None:
        supplier.email = email
    if address is not None:
        supplier.address = address
    if is_active is not None:
        supplier.is_active = is_active

    supplier.updated_by = current_user.id
    supplier.updated_at = datetime.utcnow()

    db.commit()
    db.refresh(supplier)

    return api_response({"message": "Supplier updated successfully"})


@router.delete("/suppliers/{supplier_id}")
def delete_supplier(
    supplier_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    supplier = db.query(Supplier).filter(Supplier.id == supplier_id).first()

    if not supplier:
        raise HTTPException(status_code=404, detail="Supplier not found")

    supplier.is_active = False
    supplier.updated_by = current_user.id
    supplier.updated_at = datetime.utcnow()

    db.commit()

    return api_response({"message": "Supplier deactivated"})


# =========================================================
# FLEET MANAGEMENT -- VEHICLE MAINTENANCE
#
# One row per service/repair record for a VehicleUnit. Kept simple for
# now (free-text maintenance_type, no scheduling/reminders) -- expected
# to grow once actual usage is decided.
# =========================================================
def _serialize_maintenance(record: VehicleMaintenance) -> dict:
    return {
        "id": record.id,
        "vehicle_unit_id": record.vehicle_unit_id,
        "vehicle_unit": (
            {
                "id": record.vehicle_unit.id,
                "unit_code": record.vehicle_unit.unit_code,
                "plate_number": record.vehicle_unit.plate_number,
            }
            if record.vehicle_unit
            else None
        ),
        "maintenance_type": record.maintenance_type,
        "description": record.description,
        "service_date": record.service_date,
        "next_due_date": record.next_due_date,
        "odometer_reading": record.odometer_reading,
        "cost": record.cost,
        "in_repair": bool(record.in_repair),
        "expected_return_date": record.expected_return_date,
        "repaired_at": record.repaired_at,
    }


@router.get("/vehicle-maintenance")
def get_vehicle_maintenance_records(
    vehicle_unit_id: int = None,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    query = db.query(VehicleMaintenance).options(
        joinedload(VehicleMaintenance.vehicle_unit)
    )

    if vehicle_unit_id:
        query = query.filter(VehicleMaintenance.vehicle_unit_id == vehicle_unit_id)

    records = query.order_by(VehicleMaintenance.service_date.desc()).all()

    return api_response([_serialize_maintenance(record) for record in records])


@router.post("/vehicle-maintenance")
def create_vehicle_maintenance_record(
    vehicle_unit_id: int = Form(...),
    maintenance_type: str = Form(...),
    description: str = Form(None),
    service_date: datetime = Form(...),
    next_due_date: datetime = Form(None),
    odometer_reading: int = Form(None),
    cost: float = Form(None),
    # In the shop now -- blocks dispatching the unit until marked repaired.
    in_repair: bool = Form(False),
    expected_return_date: datetime = Form(None),
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    vehicle_unit = (
        db.query(VehicleUnit).filter(VehicleUnit.id == vehicle_unit_id).first()
    )

    if not vehicle_unit:
        raise HTTPException(status_code=404, detail="Vehicle unit not found")

    record = VehicleMaintenance(
        vehicle_unit_id=vehicle_unit_id,
        maintenance_type=maintenance_type,
        description=description,
        service_date=service_date,
        next_due_date=next_due_date,
        odometer_reading=odometer_reading,
        cost=cost,
        in_repair=in_repair,
        expected_return_date=expected_return_date if in_repair else None,
        created_by=current_user.id,
    )

    db.add(record)
    db.commit()
    db.refresh(record)

    return api_response(
        {"message": "Maintenance record created successfully", "id": record.id}
    )


@router.patch("/vehicle-maintenance/{record_id}")
def update_vehicle_maintenance_record(
    record_id: int,
    maintenance_type: str = Form(None),
    description: str = Form(None),
    service_date: datetime = Form(None),
    next_due_date: datetime = Form(None),
    odometer_reading: int = Form(None),
    cost: float = Form(None),
    in_repair: bool = Form(None),
    expected_return_date: datetime = Form(None),
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    record = (
        db.query(VehicleMaintenance)
        .filter(VehicleMaintenance.id == record_id)
        .first()
    )

    if not record:
        raise HTTPException(status_code=404, detail="Maintenance record not found")

    if maintenance_type is not None:
        record.maintenance_type = maintenance_type
    if description is not None:
        record.description = description
    if service_date is not None:
        record.service_date = service_date
    if next_due_date is not None:
        record.next_due_date = next_due_date
    if odometer_reading is not None:
        record.odometer_reading = odometer_reading
    if cost is not None:
        record.cost = cost
    if expected_return_date is not None:
        record.expected_return_date = expected_return_date
    if in_repair is not None and in_repair != bool(record.in_repair):
        record.in_repair = in_repair
        # Marked repaired: the unit can be dispatched again.
        record.repaired_at = None if in_repair else datetime.utcnow()

    record.updated_by = current_user.id
    record.updated_at = datetime.utcnow()

    db.commit()
    db.refresh(record)

    return api_response({"message": "Maintenance record updated successfully"})


@router.delete("/vehicle-maintenance/{record_id}")
def delete_vehicle_maintenance_record(
    record_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    record = (
        db.query(VehicleMaintenance)
        .filter(VehicleMaintenance.id == record_id)
        .first()
    )

    if not record:
        raise HTTPException(status_code=404, detail="Maintenance record not found")

    db.delete(record)
    db.commit()

    return api_response({"message": "Maintenance record deleted"})
