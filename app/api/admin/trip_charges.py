# app/api/admin/trip_charges.py
#
# Trip Management -> Trip Charges: shortages and accidents on a trip, who
# pays what, and (once approved) deductions through payroll -- see
# app/services/trip_charge_payroll.py.

import json
from datetime import date, datetime, timezone
from decimal import ROUND_HALF_UP, Decimal

from fastapi import APIRouter, Depends, File, HTTPException, UploadFile
from pydantic import BaseModel
from sqlalchemy import or_
from sqlalchemy.orm import Session, joinedload

from app.core.database import get_db
from app.core.dependencies import get_current_user, has_editable_grant, require_role_or_module
from app.models.employees import Employee
from app.models.trip_charge import TripCharge, TripChargeAllocation
from app.models.trips import Trip, TripStatus
from app.models.user import User
from app.services import closing_period as P
from app.services.file_service import FileService
from app.services.hub_scope import (
    allowed_trip_groups,
    can_pick_helper,
    ensure_trip,
    guard_trip_scope,
    scope_trips,
    visible_trip_ids,
)
from app.utils.user_display import display_name

router = APIRouter(
    prefix="/admin/trip-charges",
    tags=["Trip Charges"],
    dependencies=[Depends(guard_trip_scope)],
)

_require_access = require_role_or_module(
    roles=["coordinator_admin", "office_admin"],
    module_key="trip_management.trip_charges",
)

# Prepare (record, notice, explanations) -> Note & mark for charging ->
# Approve. Noting and approving are their own ticks on the Org Chart (or
# superadmin), e.g. Aiza prepares, Sam notes, Fritzie approves.
NOTE_MODULE = "trip_management.trip_charges_note"
APPROVE_MODULE = "trip_management.trip_charges_approve"
OPEN_STATUSES = ("recorded", "for_explanation", "noted")

CENT = Decimal("0.01")
INSURANCE_STATUSES = ("pending", "covered", "denied", "not_claimed")
INVESTIGATION_RESULTS = ("pending", "negligent", "not_negligent")


class AllocationIn(BaseModel):
    employee_id: int
    amount: float
    deduction_per_pay: float | None = None


class ShortageItemIn(BaseModel):
    qty: float | None = None
    material_code: str | None = None
    description: str | None = None
    unit_price: float | None = None
    amount: float | None = None


class ChargeIn(BaseModel):
    charge_type: str
    trip_id: int
    incident_date: date
    description: str | None = None
    total_amount: float
    shipment_no: str | None = None
    report_reference: str | None = None
    report_date: date | None = None
    item: str | None = None
    quantity: float | None = None
    unit_cost: float | None = None
    insurance_status: str | None = None
    insurance_reference: str | None = None
    participation_amount: float | None = None
    investigation_result: str | None = None
    investigation_notes: str | None = None
    chargeable_amount: float
    chargeable_reason: str | None = None
    allocations: list[AllocationIn] = []
    # Shortage: one line per item; the total is their sum.
    items: list[ShortageItemIn] = []


class ReviseIn(ChargeIn):
    reason: str


class ExplanationIn(BaseModel):
    explanation: str


class ReasonIn(BaseModel):
    reason: str


class NoteIn(BaseModel):
    note: str | None = None


def _money(value) -> Decimal:
    return Decimal(str(value or 0)).quantize(CENT, rounding=ROUND_HALF_UP)


def _utc(value):
    return value.replace(tzinfo=timezone.utc).isoformat() if value else None


def _json_list(value) -> list:
    try:
        data = json.loads(value) if value else []
    except ValueError:
        return []
    return data if isinstance(data, list) else []


def _log(charge: TripCharge, action: str, user: User, note: str | None = None) -> None:
    entries = _json_list(charge.history)
    entries.append(
        {
            "action": action,
            "by": user.id,
            "by_name": display_name(user),
            "at": datetime.now(timezone.utc).isoformat(),
            "note": note,
        }
    )
    charge.history = json.dumps(entries)


def suggested_chargeable(
    charge_type: str,
    total,
    insurance_status: str | None,
    participation,
    investigation_result: str | None,
) -> Decimal | None:
    """What personnel pay under the ticket's rules; None = can't tell yet.
    Covered stays the participation even with negligence, since that's all
    the company actually lost."""
    total = _money(total)
    if charge_type == "shortage":
        return total
    if insurance_status == "covered":
        return min(_money(participation), total)
    if insurance_status == "denied":
        return total
    if insurance_status == "not_claimed" and investigation_result != "pending":
        return total if investigation_result == "negligent" else Decimal("0")
    return None


def _deducted(allocation: TripChargeAllocation) -> Decimal:
    return sum((_money(log.amount) for log in allocation.deduction_logs), Decimal("0"))


def _employee_name(employee: Employee | None) -> str:
    return f"{employee.first_name} {employee.last_name}" if employee else "Unknown"


def _serialize(charge: TripCharge) -> dict:
    allocations = []
    settled = charge.status == "approved"
    for allocation in charge.allocations:
        amount = _money(allocation.amount)
        deducted = _deducted(allocation)
        balance = max(amount - deducted, Decimal("0"))
        if balance > 0:
            settled = False
        allocations.append(
            {
                "id": allocation.id,
                "employee_id": allocation.employee_id,
                "employee_name": _employee_name(allocation.employee),
                "amount": float(amount),
                "deduction_per_pay": (
                    float(allocation.deduction_per_pay)
                    if allocation.deduction_per_pay is not None
                    else None
                ),
                "deducted": float(deducted),
                "balance": float(balance),
                # A revision can lower the share below what was already taken.
                "refund_due": float(max(deducted - amount, Decimal("0"))),
                "notified_at": _utc(allocation.notified_at),
                "explanation": allocation.explanation,
            }
        )

    total = _money(charge.total_amount)
    chargeable = _money(charge.chargeable_amount)
    insurer = Decimal("0")
    if charge.charge_type == "accident" and charge.insurance_status == "covered":
        insurer = max(total - _money(charge.participation_amount), Decimal("0"))
    trip = charge.trip
    return {
        "id": charge.id,
        "charge_type": charge.charge_type,
        "status": charge.status,
        "display_status": "settled" if settled else charge.status,
        "trip_id": charge.trip_id,
        "trip": _trip_summary(trip) if trip else None,
        "incident_date": charge.incident_date.isoformat() if charge.incident_date else None,
        "description": charge.description,
        "total_amount": float(total),
        "shipment_no": charge.shipment_no,
        "report_reference": charge.report_reference,
        "report_date": charge.report_date.isoformat() if charge.report_date else None,
        "item": charge.item,
        "quantity": float(charge.quantity) if charge.quantity is not None else None,
        "unit_cost": float(charge.unit_cost) if charge.unit_cost is not None else None,
        "items": _charge_items(charge),
        "insurance_status": charge.insurance_status,
        "insurance_reference": charge.insurance_reference,
        "participation_amount": (
            float(charge.participation_amount)
            if charge.participation_amount is not None
            else None
        ),
        "investigation_result": charge.investigation_result,
        "investigation_notes": charge.investigation_notes,
        "chargeable_amount": float(chargeable),
        "chargeable_reason": charge.chargeable_reason,
        "insurer_amount": float(insurer),
        "company_amount": float(max(total - insurer - chargeable, Decimal("0"))),
        "allocations": allocations,
        "attachments": _json_list(charge.attachments),
        "history": _json_list(charge.history),
        "created_by_name": display_name(charge.created_by) if charge.created_by else None,
        "created_at": _utc(charge.created_at),
        "noted_by_name": display_name(charge.noted_by) if charge.noted_by else None,
        "noted_at": _utc(charge.noted_at),
        "approved_by_name": display_name(charge.approved_by) if charge.approved_by else None,
        "approved_at": _utc(charge.approved_at),
    }


def _charge_items(charge: TripCharge) -> list[dict]:
    """The shortage lines; an older record's single item as one line."""
    lines = _json_list(charge.items)
    if lines or charge.charge_type != "shortage":
        return lines
    if not (charge.item or charge.quantity):
        return []
    qty = float(charge.quantity) if charge.quantity is not None else None
    price = float(charge.unit_cost) if charge.unit_cost is not None else None
    return [{
        "qty": qty, "material_code": None, "description": charge.item,
        "unit_price": price, "amount": float(_money(charge.total_amount)),
    }]


def _trip_summary(trip: Trip) -> dict:
    driver = trip.driver
    crew = []
    if driver and driver.employee:
        crew.append(
            {
                "employee_id": driver.employee.id,
                "name": _employee_name(driver.employee),
                "role": "Driver",
            }
        )
    for helper in trip.helpers:
        crew.append(
            {"employee_id": helper.id, "name": _employee_name(helper), "role": "Helper"}
        )
    return {
        "id": trip.id,
        "trip_code": trip.trip_code,
        "shipment_no": trip.ticket_no,
        "date": trip.start_time.date().isoformat() if trip.start_time else None,
        "origin": trip.origin_store.name if trip.origin_store else None,
        "destination": trip.destination_store.name if trip.destination_store else None,
        "vehicle": (
            " - ".join(
                dict.fromkeys(
                    filter(None, [trip.vehicle_unit.unit_code, trip.vehicle_unit.plate_number])
                )
            )
            if trip.vehicle_unit
            else None
        ),
        "crew": crew,
    }


def _clean_items(payload: ChargeIn) -> list[dict]:
    """Shortage lines with something on them; amount = qty x price when
    left blank."""
    out = []
    for row in payload.items:
        code = (row.material_code or "").strip()[:60]
        desc = (row.description or "").strip()[:255]
        amount = row.amount
        if amount is None and row.qty is not None and row.unit_price is not None:
            amount = row.qty * row.unit_price
        if not (code or desc or row.qty or amount):
            continue
        out.append({
            "qty": row.qty,
            "material_code": code or None,
            "description": desc or None,
            "unit_price": float(_money(row.unit_price)) if row.unit_price is not None else None,
            "amount": float(_money(amount)),
        })
    return out


def _validate(db: Session, payload: ChargeIn) -> None:
    if payload.charge_type not in ("shortage", "accident"):
        raise HTTPException(status_code=400, detail="Choose shortage or accident.")
    if payload.charge_type == "shortage" and payload.items:
        lines = _clean_items(payload)
        for n, line in enumerate(lines, 1):
            if (line["qty"] or 0) < 0 or (line["unit_price"] or 0) < 0 or line["amount"] < 0:
                raise HTTPException(status_code=400, detail=f"Item {n}: amounts can't be negative.")
            if not line["description"] and not line["material_code"]:
                raise HTTPException(status_code=400, detail=f"Item {n}: enter the material code or description.")
        total = sum((_money(line["amount"]) for line in lines), Decimal("0"))
        if total != _money(payload.total_amount):
            raise HTTPException(
                status_code=400,
                detail=f"The items add up to ₱{total:,.2f}, not ₱{_money(payload.total_amount):,.2f}.",
            )
    if not db.query(Trip.id).filter(Trip.id == payload.trip_id).first():
        raise HTTPException(status_code=404, detail="Trip not found.")
    if payload.total_amount <= 0:
        raise HTTPException(status_code=400, detail="Enter an amount greater than zero.")
    if payload.chargeable_amount < 0 or _money(payload.chargeable_amount) > _money(
        payload.total_amount
    ):
        raise HTTPException(
            status_code=400,
            detail="The amount charged to personnel can't be more than the total.",
        )

    if payload.charge_type == "accident":
        if (payload.insurance_status or "pending") not in INSURANCE_STATUSES:
            raise HTTPException(status_code=400, detail="Invalid insurance result.")
        if (payload.investigation_result or "pending") not in INVESTIGATION_RESULTS:
            raise HTTPException(status_code=400, detail="Invalid investigation result.")
        if payload.insurance_status == "covered" and not payload.participation_amount:
            raise HTTPException(
                status_code=400, detail="Enter the participation amount."
            )

    rule = suggested_chargeable(
        payload.charge_type,
        payload.total_amount,
        payload.insurance_status or "pending",
        payload.participation_amount,
        payload.investigation_result or "pending",
    )
    if (
        rule is not None
        and rule != _money(payload.chargeable_amount)
        and not (payload.chargeable_reason or "").strip()
    ):
        raise HTTPException(
            status_code=400,
            detail=f"The usual charge is ₱{rule:,.2f}. Give a reason for a different amount.",
        )

    ids = [row.employee_id for row in payload.allocations]
    if len(ids) != len(set(ids)):
        raise HTTPException(status_code=400, detail="Each person can only be listed once.")
    if ids:
        found = db.query(Employee.id).filter(Employee.id.in_(ids)).count()
        if found != len(ids):
            raise HTTPException(status_code=400, detail="Employee not found.")
    for row in payload.allocations:
        if row.amount < 0:
            raise HTTPException(status_code=400, detail="A share can't be negative.")
        if row.deduction_per_pay is not None and row.deduction_per_pay <= 0:
            raise HTTPException(
                status_code=400, detail="The per-cutoff amount must be more than zero."
            )


def _ensure_shares_add_up(charge: TripCharge) -> None:
    total = sum((_money(a.amount) for a in charge.allocations), Decimal("0"))
    chargeable = _money(charge.chargeable_amount)
    if total != chargeable:
        raise HTTPException(
            status_code=400,
            detail=f"Shares add up to ₱{total:,.2f} but the charge is ₱{chargeable:,.2f}.",
        )


def _apply_fields(charge: TripCharge, payload: ChargeIn) -> None:
    is_shortage = payload.charge_type == "shortage"
    charge.charge_type = payload.charge_type
    charge.trip_id = payload.trip_id
    charge.incident_date = payload.incident_date
    charge.description = (payload.description or "").strip() or None
    charge.total_amount = _money(payload.total_amount)
    charge.chargeable_amount = _money(payload.chargeable_amount)
    charge.chargeable_reason = (payload.chargeable_reason or "").strip() or None
    charge.shipment_no = payload.shipment_no if is_shortage else None
    charge.report_reference = payload.report_reference if is_shortage else None
    charge.report_date = payload.report_date if is_shortage else None
    lines = _clean_items(payload) if is_shortage else []
    charge.items = json.dumps(lines) if lines else None
    if lines:
        # Summary for lists / older screens.
        names = [line["description"] or line["material_code"] for line in lines]
        charge.item = "; ".join(n for n in names if n)[:255] or None
        charge.quantity = sum((line["qty"] or 0) for line in lines)
        charge.unit_cost = lines[0]["unit_price"] if len(lines) == 1 else None
    else:
        charge.item = payload.item if is_shortage else None
        charge.quantity = payload.quantity if is_shortage else None
        charge.unit_cost = payload.unit_cost if is_shortage else None
    charge.insurance_status = None if is_shortage else payload.insurance_status or "pending"
    charge.insurance_reference = None if is_shortage else payload.insurance_reference
    charge.participation_amount = None if is_shortage else payload.participation_amount
    charge.investigation_result = (
        None if is_shortage else payload.investigation_result or "pending"
    )
    charge.investigation_notes = None if is_shortage else payload.investigation_notes


def _sync_allocations(charge: TripCharge, rows: list[AllocationIn]) -> list[TripChargeAllocation]:
    """Matches people by employee. A changed share needs a new notice, so its
    notified_at is cleared. Someone removed after deductions stays at ₱0, so
    their refund still shows. Returns allocations whose share changed."""
    existing = {a.employee_id: a for a in charge.allocations}
    changed = []
    for row in rows:
        allocation = existing.pop(row.employee_id, None)
        amount = _money(row.amount)
        per_pay = _money(row.deduction_per_pay) if row.deduction_per_pay else None
        if allocation is None:
            allocation = TripChargeAllocation(
                employee_id=row.employee_id, amount=amount, deduction_per_pay=per_pay
            )
            charge.allocations.append(allocation)
            changed.append(allocation)
            continue
        if _money(allocation.amount) != amount:
            allocation.notified_at = None
            changed.append(allocation)
        allocation.amount = amount
        allocation.deduction_per_pay = per_pay
    for allocation in existing.values():
        if allocation.deduction_logs:
            allocation.amount = Decimal("0")
            changed.append(allocation)
        else:
            charge.allocations.remove(allocation)
    return changed


def _get_charge(db: Session, charge_id: int) -> TripCharge:
    charge = (
        db.query(TripCharge)
        .options(
            joinedload(TripCharge.allocations).joinedload(TripChargeAllocation.employee),
            joinedload(TripCharge.allocations).joinedload(TripChargeAllocation.deduction_logs),
        )
        .filter(TripCharge.id == charge_id)
        .first()
    )
    if not charge:
        raise HTTPException(status_code=404, detail="Charge not found.")
    return charge


def _ensure_can_note(db: Session, user: User) -> None:
    if not has_editable_grant(db, user, [NOTE_MODULE]):
        raise HTTPException(
            status_code=403, detail="You don't have access to note trip charges."
        )


def _ready_for_decision(charge: TripCharge) -> None:
    """Results in, shares add up, and everyone charged was told."""
    if charge.charge_type == "accident" and (
        charge.insurance_status == "pending" or charge.investigation_result == "pending"
    ):
        raise HTTPException(
            status_code=400,
            detail="Enter the insurance and investigation results first.",
        )
    if _money(charge.chargeable_amount) > 0:
        _ensure_shares_add_up(charge)
        if any(a.notified_at is None for a in charge.allocations if _money(a.amount) > 0):
            raise HTTPException(
                status_code=400,
                detail="Give the notice first so each person can explain.",
            )


def _back_to_preparer(charge: TripCharge) -> None:
    """Undo the note: back to For Explanation (or Recorded if someone
    hasn't been told yet)."""
    charge.status = (
        "for_explanation"
        if charge.allocations and all(a.notified_at for a in charge.allocations)
        else "recorded"
    )
    charge.noted_by_user_id = None
    charge.noted_at = None


def _ensure_can_approve(db: Session, user: User) -> None:
    if not has_editable_grant(db, user, [APPROVE_MODULE]):
        raise HTTPException(
            status_code=403, detail="You don't have access to approve trip charges."
        )


def _anyone_else_holds(db: Session, module_key: str) -> bool:
    """Someone (not a superadmin) has this Org Chart tick with Can edit."""
    from app.models.employee_module_access import EmployeeModuleAccess

    return (
        db.query(EmployeeModuleAccess.id)
        .join(Employee, Employee.id == EmployeeModuleAccess.employee_id)
        .filter(
            Employee.is_active == 1,
            Employee.has_custom_module_access.is_(True),
            EmployeeModuleAccess.module_key == module_key,
            EmployeeModuleAccess.can_edit.is_(True),
        )
        .first()
        is not None
    )


def _waits_on(db: Session, user: User, module_key: str) -> bool:
    """Has the tick. A superadmin only gets the alert when no one else has
    it, so the bell isn't noisy once the Org Chart is set up."""
    role = user.role.value if hasattr(user.role, "value") else user.role
    if role == "superadmin":
        return not _anyone_else_holds(db, module_key)
    return has_editable_grant(db, user, [module_key])


@router.get("/waiting")
def waiting_for_me(
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """The bell: charges waiting on me. Noter -- prepared and ready to note
    (everyone charged was told, or nothing is charged). Approver -- noted.
    Preparer -- ones I recorded that were returned to me. Disappears once
    acted on, so there's nothing to acknowledge."""
    items = []
    can_note = _waits_on(db, current_user, NOTE_MODULE)
    can_approve = _waits_on(db, current_user, APPROVE_MODULE)
    charges = (
        db.query(TripCharge)
        .options(joinedload(TripCharge.allocations).joinedload(TripChargeAllocation.employee))
        .filter(
            TripCharge.status.in_(OPEN_STATUSES),
            TripCharge.charge_type != "liquidation",
        )
        .order_by(TripCharge.id.asc())
        .all()
    )
    seen = visible_trip_ids(
        db, [c.trip_id for c in charges], allowed_trip_groups(db, current_user)
    )
    for charge in charges:
        if charge.trip_id not in seen:
            continue
        kind = "Shortage" if charge.charge_type == "shortage" else "Accident"
        amount = f"₱{_money(charge.chargeable_amount):,.2f}"
        names = ", ".join(_employee_name(a.employee) for a in charge.allocations) or "no one yet"
        history = _json_list(charge.history)
        last = history[-1] if history else {}
        step = None
        if charge.status == "noted" and can_approve:
            step = "approve"
            message = f"{kind} {amount} ({names}) is noted for charging and waiting for your approval."
        elif charge.status in ("recorded", "for_explanation") and last.get("action") == "returned" and (
            charge.created_by_user_id == current_user.id
        ):
            step = "returned"
            message = f"{kind} {amount} ({names}) was returned to you: {last.get('note') or 'see history'}."
        elif charge.status in ("recorded", "for_explanation") and can_note:
            told = all(a.notified_at for a in charge.allocations if _money(a.amount) > 0)
            ready = _money(charge.chargeable_amount) <= 0 or (charge.allocations and told)
            if charge.charge_type == "accident" and (
                charge.insurance_status == "pending" or charge.investigation_result == "pending"
            ):
                ready = False
            if ready:
                step = "note"
                message = f"{kind} {amount} ({names}) is prepared and waiting for you to note it."
        if step:
            items.append(
                {
                    "id": f"{charge.id}:{charge.status}:{len(history)}",
                    "charge_id": charge.id,
                    "step": step,
                    "message": message,
                    "since": last.get("at") or _utc(charge.created_at),
                }
            )
    return items


@router.get("/trip-lookup")
def lookup_trips(
    q: str = "",
    db: Session = Depends(get_db),
    current_user: User = Depends(_require_access),
):
    """Finds a trip by shipment number or trip code, newest first."""
    q = q.strip()
    if len(q) < 2:
        return []
    trips = (
        scope_trips(db.query(Trip), allowed_trip_groups(db, current_user))
        .filter(
            Trip.status != TripStatus.CANCELLED,
            or_(Trip.ticket_no.ilike(f"%{q}%"), Trip.trip_code.ilike(f"%{q}%")),
        )
        .order_by(Trip.id.desc())
        .limit(20)
        .all()
    )
    return [_trip_summary(trip) for trip in trips]


def _is_trip_crew(employee: Employee) -> bool:
    text = f"{employee.position or ''} {employee.department or ''}".lower()
    return "driver" in text or "helper" in text


@router.get("/employees")
def list_employee_options(
    db: Session = Depends(get_db),
    current_user: User = Depends(_require_access),
):
    """Anyone can be made responsible, not only the trip's crew -- inactive
    (resigned / separated) employees too, marked and listed after the
    active ones. Someone limited to CDC / CPDC doesn't get the other
    drivers and helpers."""
    employees = db.query(Employee).order_by(Employee.first_name.asc(), Employee.last_name.asc()).all()
    allowed = allowed_trip_groups(db, current_user)
    if allowed is not None:
        employees = [e for e in employees if can_pick_helper(e, allowed) or not _is_trip_crew(e)]
    employees.sort(key=lambda e: 0 if e.is_active else 1)
    return [
        {
            "id": e.id,
            "label": _employee_name(e) + ("" if e.is_active else " (inactive)"),
            "is_active": bool(e.is_active),
        }
        for e in employees
    ]


@router.get("")
def list_charges(
    charge_type: str | None = None,
    status: str | None = None,
    db: Session = Depends(get_db),
    current_user: User = Depends(_require_access),
):
    query = db.query(TripCharge).options(
        joinedload(TripCharge.allocations).joinedload(TripChargeAllocation.employee),
        joinedload(TripCharge.allocations).joinedload(TripChargeAllocation.deduction_logs),
    )
    if charge_type:
        query = query.filter(TripCharge.charge_type == charge_type)
    else:
        # Unspent trip budgets deducted in payroll are handled on Trip
        # Expenses (app/api/trip_expenses.py), not here.
        query = query.filter(TripCharge.charge_type != "liquidation")
    charges = query.order_by(TripCharge.id.desc()).all()
    seen = visible_trip_ids(
        db, [c.trip_id for c in charges], allowed_trip_groups(db, current_user)
    )
    rows = [_serialize(c) for c in charges if c.trip_id in seen]
    if status:
        rows = [r for r in rows if r["display_status"] == status]
    return rows


@router.post("")
def create_charge(
    payload: ChargeIn,
    db: Session = Depends(get_db),
    current_user: User = Depends(_require_access),
):
    ensure_trip(db, current_user, payload.trip_id)
    _validate(db, payload)
    P.ensure_open(db, payload.incident_date, "a trip charge")
    charge = TripCharge(status="recorded", created_by_user_id=current_user.id)
    _apply_fields(charge, payload)
    _sync_allocations(charge, payload.allocations)
    _log(charge, "recorded", current_user)
    db.add(charge)
    db.commit()
    return _serialize(_get_charge(db, charge.id))


@router.put("/{charge_id}")
def update_charge(
    charge_id: int,
    payload: ChargeIn,
    db: Session = Depends(get_db),
    current_user: User = Depends(_require_access),
):
    """Before approval. A changed share goes back for a new notice; an edit
    after it was noted goes back to be noted again."""
    charge = _get_charge(db, charge_id)
    if charge.status not in OPEN_STATUSES:
        raise HTTPException(
            status_code=400, detail="Only a charge not yet approved can be edited."
        )
    ensure_trip(db, current_user, payload.trip_id)
    _validate(db, payload)
    P.ensure_open(db, charge.incident_date, "a trip charge")
    P.ensure_open(db, payload.incident_date, "a trip charge")
    _apply_fields(charge, payload)
    _sync_allocations(charge, payload.allocations)
    db.flush()
    was_noted = charge.status == "noted"
    if was_noted:
        _back_to_preparer(charge)
    elif charge.status == "for_explanation" and any(
        a.notified_at is None for a in charge.allocations
    ):
        charge.status = "recorded"
    _log(charge, "edited", current_user, "needs noting again" if was_noted else None)
    db.commit()
    return _serialize(_get_charge(db, charge_id))


@router.post("/{charge_id}/attachments")
def add_attachment(
    charge_id: int,
    file: UploadFile = File(...),
    db: Session = Depends(get_db),
    current_user: User = Depends(_require_access),
):
    charge = _get_charge(db, charge_id)
    url = FileService().upload(file, f"trip_charges/{charge_id}")
    charge.attachments = json.dumps(_json_list(charge.attachments) + [url])
    db.commit()
    return _serialize(_get_charge(db, charge_id))


@router.post("/{charge_id}/record-notice")
def record_notice(
    charge_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(_require_access),
):
    """Records that each person was told what they're being charged, so they
    can explain before it's approved. HR tells them in person for now: no
    screen shows employees their charges yet."""
    charge = _get_charge(db, charge_id)
    if charge.status not in ("recorded", "for_explanation"):
        raise HTTPException(status_code=400, detail="This charge was already noted or decided.")
    if charge.charge_type == "accident" and (
        charge.insurance_status == "pending" or charge.investigation_result == "pending"
    ):
        raise HTTPException(
            status_code=400,
            detail="Enter the insurance and investigation results first.",
        )
    if _money(charge.chargeable_amount) <= 0:
        raise HTTPException(
            status_code=400, detail="Nothing is charged, so no notice is needed."
        )
    _ensure_shares_add_up(charge)

    pending = [a for a in charge.allocations if a.notified_at is None]
    now = datetime.utcnow()
    for allocation in pending:
        allocation.notified_at = now
    charge.status = "for_explanation"
    _log(charge, "notice_recorded", current_user)
    db.commit()
    return _serialize(_get_charge(db, charge_id))


@router.post("/{charge_id}/allocations/{allocation_id}/explanation")
def save_explanation(
    charge_id: int,
    allocation_id: int,
    payload: ExplanationIn,
    db: Session = Depends(get_db),
    current_user: User = Depends(_require_access),
):
    charge = _get_charge(db, charge_id)
    if charge.status not in ("recorded", "for_explanation"):
        raise HTTPException(
            status_code=400, detail="Explanations are closed once the charge is noted."
        )
    allocation = next((a for a in charge.allocations if a.id == allocation_id), None)
    if not allocation:
        raise HTTPException(status_code=404, detail="Person not found on this charge.")
    allocation.explanation = payload.explanation.strip() or None
    _log(charge, "explanation_saved", current_user, _employee_name(allocation.employee))
    db.commit()
    return _serialize(_get_charge(db, charge_id))


@router.post("/{charge_id}/note")
def note_charge(
    charge_id: int,
    payload: NoteIn | None = None,
    db: Session = Depends(get_db),
    current_user: User = Depends(_require_access),
):
    """Step 2: checked and marked for charging; goes to the approver. A
    charge of ₱0 (e.g. not at fault) needs no notice."""
    _ensure_can_note(db, current_user)
    charge = _get_charge(db, charge_id)
    if charge.status not in ("recorded", "for_explanation"):
        raise HTTPException(status_code=400, detail="This charge was already noted or decided.")
    _ready_for_decision(charge)
    charge.status = "noted"
    charge.noted_by_user_id = current_user.id
    charge.noted_at = datetime.utcnow()
    note = ((payload.note if payload else None) or "").strip() or None
    _log(charge, "noted", current_user, note)
    db.commit()
    return _serialize(_get_charge(db, charge_id))


@router.post("/{charge_id}/return")
def return_charge(
    charge_id: int,
    payload: ReasonIn,
    db: Session = Depends(get_db),
    current_user: User = Depends(_require_access),
):
    """The noter (before noting) or the approver (after) sends it back to
    the preparer with a reason."""
    charge = _get_charge(db, charge_id)
    if charge.status == "noted":
        _ensure_can_approve(db, current_user)
    elif charge.status in ("recorded", "for_explanation"):
        _ensure_can_note(db, current_user)
    else:
        raise HTTPException(status_code=400, detail="This charge was already decided.")
    if not payload.reason.strip():
        raise HTTPException(status_code=400, detail="Give a reason for returning it.")
    _back_to_preparer(charge)
    _log(charge, "returned", current_user, payload.reason.strip())
    db.commit()
    return _serialize(_get_charge(db, charge_id))


@router.post("/{charge_id}/approve")
def approve_charge(
    charge_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(_require_access),
):
    """Step 3: starts the deductions. Only after it's noted."""
    _ensure_can_approve(db, current_user)
    charge = _get_charge(db, charge_id)
    if charge.status in ("recorded", "for_explanation"):
        raise HTTPException(
            status_code=400, detail="This charge has to be noted for charging first."
        )
    if charge.status != "noted":
        raise HTTPException(status_code=400, detail="This charge was already decided.")
    _ready_for_decision(charge)
    charge.status = "approved"
    charge.approved_by_user_id = current_user.id
    charge.approved_at = datetime.utcnow()
    _log(charge, "approved", current_user)
    db.commit()
    return _serialize(_get_charge(db, charge_id))


@router.post("/{charge_id}/revise")
def revise_charge(
    charge_id: int,
    payload: ReviseIn,
    db: Session = Depends(get_db),
    current_user: User = Depends(_require_access),
):
    """After approval, e.g. the insurer's answer changed. Deductions already
    made stay on record; someone left with more deducted than they now owe
    shows a refund due."""
    _ensure_can_approve(db, current_user)
    charge = _get_charge(db, charge_id)
    if charge.status != "approved":
        raise HTTPException(status_code=400, detail="Only an approved charge can be revised.")
    if not payload.reason.strip():
        raise HTTPException(status_code=400, detail="Give a reason for the revision.")
    if payload.charge_type != charge.charge_type or payload.trip_id != charge.trip_id:
        raise HTTPException(
            status_code=400, detail="The type and trip of an approved charge can't change."
        )
    _validate(db, payload)
    P.ensure_open(db, charge.incident_date, "a trip charge")
    P.ensure_open(db, payload.incident_date, "a trip charge")
    before = _money(charge.chargeable_amount)
    _apply_fields(charge, payload)
    _sync_allocations(charge, payload.allocations)
    db.flush()
    _ensure_shares_add_up(charge)
    now = datetime.utcnow()
    for allocation in charge.allocations:
        if allocation.notified_at is None:
            allocation.notified_at = now
    _log(
        charge,
        "revised",
        current_user,
        f"₱{before:,.2f} to ₱{_money(charge.chargeable_amount):,.2f}: {payload.reason.strip()}",
    )
    db.commit()
    return _serialize(_get_charge(db, charge_id))


@router.post("/{charge_id}/cancel")
def cancel_charge(
    charge_id: int,
    payload: ReasonIn,
    db: Session = Depends(get_db),
    current_user: User = Depends(_require_access),
):
    charge = _get_charge(db, charge_id)
    if charge.status == "approved":
        _ensure_can_approve(db, current_user)
    if charge.status == "cancelled":
        raise HTTPException(status_code=400, detail="This charge is already cancelled.")
    P.ensure_open(db, charge.incident_date, "a trip charge")
    if not payload.reason.strip():
        raise HTTPException(status_code=400, detail="Give a reason for cancelling.")
    if any(_deducted(a) > 0 for a in charge.allocations):
        raise HTTPException(
            status_code=400,
            detail="Deductions were already made. Revise the charge instead.",
        )
    charge.status = "cancelled"
    _log(charge, "cancelled", current_user, payload.reason.strip())
    db.commit()
    return _serialize(_get_charge(db, charge_id))
