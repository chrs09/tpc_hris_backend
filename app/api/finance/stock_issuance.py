# app/api/finance/stock_issuance.py
#
# Finance -> Stock Issuance: auto parts and other stock items that aren't
# fitted to a truck straight away but kept by the stock keeper.
# Stock comes in from Finance -> Expenses lines charged to "stock item"
# (cancelled expenses don't count) and goes out here, issued to a truck or
# to someone / somewhere else. Issuances are voided, never deleted.
#
# Each issue is costed at the item's average cost when issued (all stock-in
# lines: total amount / total qty) and posts as an expense to the truck on
# the issue date -- the item's category, and its cost center (the
# category's, else Fleet Maintenance). Finance -> Expense Summary counts it
# there.
#
# Access: finance.stock_issuance, or the older Fleet Management tick
# fleet_management.stock_issuance (or superadmin).

from datetime import date as date_type, datetime, timedelta
from decimal import Decimal

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy import func
from sqlalchemy.orm import Session

from app.core.database import get_db
from app.core.dependencies import require_role_or_module
from app.models.employees import Employee
from app.models.expense_setup import ExpenseCostCenter, ExpenseParticular, StockIssuance
from app.models.finance_expense import FinanceExpense
from app.models.finance_expense_item import FinanceExpenseItem
from app.models.user import User
from app.models.vehicle_unit import VehicleUnit
from app.services import closing_period as P
from app.utils.user_display import display_name

router = APIRouter(prefix="/stock", tags=["Stock Issuance"])

_require_stock = require_role_or_module(
    roles=[], module_key=["finance.stock_issuance", "fleet_management.stock_issuance"]
)

# Why it was issued (the issue form's Reason).
REASONS = ("Repair job", "Preventive maintenance", "Replacement", "Breakdown", "Other")
FALLBACK_COST_CENTER = "fleet maintenance"
PH_OFFSET = timedelta(hours=8)
CENT = Decimal("0.01")


def _num(value) -> float:
    return float(value or 0)


def _today() -> date_type:
    return (datetime.utcnow() + PH_OFFSET).date()


def issue_number(issuance_id: int) -> str:
    return f"SI-{issuance_id:04d}"


def _stock_in_query(db: Session):
    """Expense lines that put items into stock."""
    return (
        db.query(FinanceExpenseItem)
        .join(FinanceExpense, FinanceExpense.id == FinanceExpenseItem.expense_id)
        .filter(
            FinanceExpenseItem.charged_to == "stock_item",
            FinanceExpenseItem.particular_id.isnot(None),
            func.coalesce(FinanceExpense.status, "") != "Cancelled",
        )
    )


def _received(db: Session) -> dict:
    rows = (
        _stock_in_query(db)
        .with_entities(FinanceExpenseItem.particular_id, func.sum(FinanceExpenseItem.qty))
        .group_by(FinanceExpenseItem.particular_id)
        .all()
    )
    return {pid: Decimal(str(q or 0)) for pid, q in rows}


def _issued(db: Session) -> dict:
    rows = (
        db.query(StockIssuance.particular_id, func.sum(StockIssuance.qty))
        .filter(StockIssuance.voided_at.is_(None))
        .group_by(StockIssuance.particular_id)
        .all()
    )
    return {pid: Decimal(str(q or 0)) for pid, q in rows}


def average_costs(db: Session) -> dict:
    """Average cost each per stock item: every stock-in line's amount
    (qty x price when the amount is blank) over the qty bought."""
    totals: dict = {}
    for pid, qty, price, amount in _stock_in_query(db).with_entities(
        FinanceExpenseItem.particular_id,
        FinanceExpenseItem.qty,
        FinanceExpenseItem.unit_price,
        FinanceExpenseItem.amount,
    ):
        qty = Decimal(str(qty or 0))
        if qty <= 0:
            continue
        cost = Decimal(str(amount)) if amount is not None else qty * Decimal(str(price or 0))
        q, c = totals.get(pid, (Decimal("0"), Decimal("0")))
        totals[pid] = (q + qty, c + cost)
    return {pid: (c / q).quantize(CENT) for pid, (q, c) in totals.items() if q}


def on_hand(db: Session, particular_id: int) -> Decimal:
    return _received(db).get(particular_id, Decimal("0")) - _issued(db).get(particular_id, Decimal("0"))


def _status(left: Decimal, reorder_level) -> str:
    if left <= 0:
        return "out"
    if reorder_level is not None and left <= Decimal(str(reorder_level)):
        return "reorder"
    return "ok"


def _fallback_center(db: Session):
    return (
        db.query(ExpenseCostCenter)
        .filter(func.lower(ExpenseCostCenter.name) == FALLBACK_COST_CENTER, ExpenseCostCenter.is_active.is_(True))
        .first()
    )


def _posting(item: ExpenseParticular, fallback) -> tuple:
    """(category, cost center) an issue of this item posts to."""
    category = item.category
    center = category.cost_center if category and category.cost_center_id else fallback
    return category, center


def _stock_items(db: Session) -> list[ExpenseParticular]:
    received = _received(db)
    issued = _issued(db)
    ids = set(received) | set(issued)
    return (
        db.query(ExpenseParticular)
        .filter((ExpenseParticular.is_stock_item.is_(True)) | (ExpenseParticular.id.in_(ids or [0])))
        .order_by(ExpenseParticular.name)
        .all()
    )


@router.get("/items")
def list_stock_items(
    db: Session = Depends(get_db),
    current_user: User = Depends(_require_stock),
):
    """Every stock item with what came in, what went out, what's left, its
    average cost, reorder level and where an issue posts."""
    received = _received(db)
    issued = _issued(db)
    avg = average_costs(db)
    fallback = _fallback_center(db)

    # Latest stock-in line per item: unit, price and date.
    latest = {}
    for line, exp_date, created in (
        _stock_in_query(db)
        .with_entities(FinanceExpenseItem, FinanceExpense.date, FinanceExpense.created_at)
        .order_by(FinanceExpense.created_at.desc())
        .all()
    ):
        latest.setdefault(line.particular_id, (line, exp_date or (created.date() if created else None)))

    out = []
    for p in _stock_items(db):
        got = received.get(p.id, Decimal("0"))
        gone = issued.get(p.id, Decimal("0"))
        left = got - gone
        line, last_date = latest.get(p.id, (None, None))
        category, center = _posting(p, fallback)
        cost = avg.get(p.id)
        out.append(
            {
                "id": p.id,
                "name": p.name,
                "unit": (line.unit if line else None) or p.default_unit,
                "received": _num(got),
                "issued": _num(gone),
                "on_hand": _num(left),
                "average_cost": _num(cost) if cost is not None else None,
                "value": _num((left * cost).quantize(CENT)) if cost is not None and left > 0 else 0.0,
                "reorder_level": _num(p.reorder_level) if p.reorder_level is not None else None,
                "status": _status(left, p.reorder_level),
                "last_unit_price": _num(line.unit_price) if line and line.unit_price is not None else None,
                "last_received_on": last_date,
                "category_id": category.id if category else None,
                "category_name": category.name if category else None,
                "cost_center_id": center.id if center else None,
                "cost_center_name": center.name if center else None,
                "is_active": bool(p.is_active),
            }
        )
    return out


@router.get("/summary")
def stock_summary(
    db: Session = Depends(get_db),
    current_user: User = Depends(_require_stock),
):
    """The page's three numbers: stock value on hand, issued this month
    (PH month, at the cost each when issued) and items at or below their
    reorder level."""
    received = _received(db)
    issued = _issued(db)
    avg = average_costs(db)
    value = Decimal("0")
    low = 0
    for p in _stock_items(db):
        left = received.get(p.id, Decimal("0")) - issued.get(p.id, Decimal("0"))
        if left > 0 and p.id in avg:
            value += left * avg[p.id]
        # Active items bought at least once that are out or at / below
        # their reorder level.
        if p.is_active and p.id in received and _status(left, p.reorder_level) != "ok":
            low += 1
    start = _today().replace(day=1)
    month_issued = Decimal("0")
    for qty, unit_cost, pid in (
        db.query(StockIssuance.qty, StockIssuance.unit_cost, StockIssuance.particular_id)
        .filter(StockIssuance.voided_at.is_(None), StockIssuance.issued_on >= start)
        .all()
    ):
        cost = Decimal(str(unit_cost)) if unit_cost is not None else avg.get(pid, Decimal("0"))
        month_issued += Decimal(str(qty or 0)) * cost
    return {
        "value_on_hand": _num(value.quantize(CENT)),
        "issued_this_month": _num(month_issued.quantize(CENT)),
        "month_label": start.strftime("%B %Y"),
        "low_stock": low,
    }


class ReorderIn(BaseModel):
    reorder_level: float | None = None


@router.patch("/items/{particular_id}/reorder-level")
def set_reorder_level(
    particular_id: int,
    payload: ReorderIn,
    db: Session = Depends(get_db),
    current_user: User = Depends(_require_stock),
):
    p = db.get(ExpenseParticular, particular_id)
    if not p:
        raise HTTPException(status_code=404, detail="Item not found.")
    level = payload.reorder_level
    if level is not None and level < 0:
        raise HTTPException(status_code=400, detail="The reorder level can't be negative.")
    p.reorder_level = Decimal(str(level)) if level is not None else None
    db.commit()
    return {"id": p.id, "reorder_level": _num(p.reorder_level) if p.reorder_level is not None else None}


@router.get("/items/{particular_id}/history")
def item_history(
    particular_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(_require_stock),
):
    """Ins (expense lines) and outs (issuances) for one item, newest first."""
    p = db.get(ExpenseParticular, particular_id)
    if not p:
        raise HTTPException(status_code=404, detail="Item not found.")
    ins = (
        _stock_in_query(db)
        .filter(FinanceExpenseItem.particular_id == particular_id)
        .with_entities(FinanceExpenseItem, FinanceExpense)
        .all()
    )
    rows = [
        {
            "kind": "in",
            "date": exp.date or (exp.created_at.date() if exp.created_at else None),
            "qty": _num(line.qty),
            "unit": line.unit,
            "unit_price": _num(line.unit_price) if line.unit_price is not None else None,
            "expense_id": exp.id,
            "expense_number": exp.expense_number,
            "supplier": exp.supplier,
        }
        for line, exp in ins
    ]
    rows += [_serialize_issuance(db, i) | {"kind": "out", "date": i.issued_on} for i in
             db.query(StockIssuance).filter(StockIssuance.particular_id == particular_id).all()]
    rows.sort(key=lambda r: (r["date"] or date_type.min), reverse=True)
    return {"name": p.name, "on_hand": _num(on_hand(db, particular_id)), "rows": rows}


def _employee_name(e: Employee | None) -> str | None:
    if not e:
        return None
    return " ".join(x for x in (e.first_name, e.last_name) if x) or None


def _serialize_issuance(db: Session, i: StockIssuance, names: dict | None = None) -> dict:
    vehicle = db.get(VehicleUnit, i.vehicle_id) if i.vehicle_id else None
    if names is None:
        ids = [x for x in (i.issued_by_user_id, i.voided_by_user_id) if x]
        names = {u.id: display_name(u) for u in db.query(User).filter(User.id.in_(ids or [0])).all()}
    unit_cost = _num(i.unit_cost) if i.unit_cost is not None else None
    return {
        "id": i.id,
        "number": issue_number(i.id),
        "particular_id": i.particular_id,
        "item_name": i.particular.name if i.particular else None,
        "unit": i.particular.default_unit if i.particular else None,
        "qty": _num(i.qty),
        "unit_cost": unit_cost,
        "cost": _num((Decimal(str(i.qty)) * Decimal(str(i.unit_cost))).quantize(CENT)) if i.unit_cost is not None else None,
        "vehicle_id": i.vehicle_id,
        "vehicle_plate": vehicle.plate_number if vehicle else None,
        "issued_to": i.issued_to,
        "received_by_employee_id": i.received_by_employee_id,
        "received_by_name": _employee_name(i.received_by) or i.issued_to,
        "received_by_position": i.received_by.position if i.received_by else None,
        "reason": i.reason,
        "work_order_no": i.work_order_no,
        "category_name": i.category.name if i.category else None,
        "cost_center_name": i.cost_center.name if i.cost_center else None,
        "issued_on": i.issued_on,
        "notes": i.notes,
        "issued_by_name": names.get(i.issued_by_user_id),
        "created_at": i.created_at,
        "voided_at": i.voided_at,
        "voided_by_name": names.get(i.voided_by_user_id),
        "void_reason": i.void_reason,
    }


@router.get("/issuances")
def list_issuances(
    limit: int = 100,
    db: Session = Depends(get_db),
    current_user: User = Depends(_require_stock),
):
    rows = (
        db.query(StockIssuance)
        .order_by(StockIssuance.issued_on.desc(), StockIssuance.id.desc())
        .limit(max(1, min(limit, 500)))
        .all()
    )
    ids = {x for i in rows for x in (i.issued_by_user_id, i.voided_by_user_id) if x}
    names = {u.id: display_name(u) for u in db.query(User).filter(User.id.in_(ids or [0])).all()}
    return [_serialize_issuance(db, i, names) for i in rows]


@router.get("/receivers")
def list_receivers(
    db: Session = Depends(get_db),
    current_user: User = Depends(_require_stock),
):
    """Active employees, for "Received by"."""
    rows = (
        db.query(Employee.id, Employee.first_name, Employee.last_name, Employee.position)
        .filter(Employee.is_active == 1)
        .order_by(Employee.first_name, Employee.last_name)
        .all()
    )
    return [
        {"id": r.id, "name": " ".join(x for x in (r.first_name, r.last_name) if x), "position": r.position}
        for r in rows
    ]


@router.get("/next-number")
def next_number(
    db: Session = Depends(get_db),
    current_user: User = Depends(_require_stock),
):
    """The number the next issue will most likely get (shown on the form;
    the saved issue keeps the real one)."""
    last = db.query(func.max(StockIssuance.id)).scalar() or 0
    return {"number": issue_number(last + 1), "reasons": list(REASONS)}


class IssueIn(BaseModel):
    particular_id: int
    qty: float
    vehicle_id: int | None = None
    issued_to: str | None = None
    issued_on: date_type | None = None
    notes: str | None = None
    reason: str | None = None
    work_order_no: str | None = None
    received_by_employee_id: int | None = None


@router.post("/issuances")
def issue_stock(
    payload: IssueIn,
    db: Session = Depends(get_db),
    current_user: User = Depends(_require_stock),
):
    p = db.get(ExpenseParticular, payload.particular_id)
    if not p:
        raise HTTPException(status_code=404, detail="Item not found.")
    qty = Decimal(str(payload.qty or 0))
    if qty <= 0:
        raise HTTPException(status_code=400, detail="Enter how many to issue.")
    issued_to = " ".join((payload.issued_to or "").split())[:150] or None
    receiver = None
    if payload.received_by_employee_id:
        receiver = db.get(Employee, payload.received_by_employee_id)
        if not receiver:
            raise HTTPException(status_code=400, detail="That employee doesn't exist.")
    if payload.vehicle_id:
        if not db.get(VehicleUnit, payload.vehicle_id):
            raise HTTPException(status_code=400, detail="That truck doesn't exist.")
    elif not issued_to and not receiver:
        raise HTTPException(status_code=400, detail="Pick the truck, or say who or where it's issued to.")
    reason = " ".join((payload.reason or "").split())[:40] or None
    left = on_hand(db, p.id)
    if qty > left:
        raise HTTPException(
            status_code=400,
            detail=f"Only {_num(left):g} {p.name} left in stock.",
        )
    issued_on = payload.issued_on or _today()
    if issued_on > _today():
        raise HTTPException(status_code=400, detail="The issue date can't be in the future.")
    P.ensure_open(db, issued_on, "a stock issuance")
    category, center = _posting(p, _fallback_center(db))
    issuance = StockIssuance(
        particular_id=p.id,
        qty=qty,
        vehicle_id=payload.vehicle_id or None,
        issued_to=issued_to,
        issued_on=issued_on,
        notes=" ".join((payload.notes or "").split())[:255] or None,
        unit_cost=average_costs(db).get(p.id),
        reason=reason,
        work_order_no=" ".join((payload.work_order_no or "").split())[:50] or None,
        received_by_employee_id=receiver.id if receiver else None,
        category_id=category.id if category else None,
        cost_center_id=center.id if center else None,
        issued_by_user_id=current_user.id,
    )
    db.add(issuance)
    db.commit()
    db.refresh(issuance)
    return _serialize_issuance(db, issuance)


class VoidIn(BaseModel):
    reason: str | None = None


@router.post("/issuances/{issuance_id}/void")
def void_issuance(
    issuance_id: int,
    payload: VoidIn,
    db: Session = Depends(get_db),
    current_user: User = Depends(_require_stock),
):
    """Undo an issuance entered by mistake: the items go back into stock."""
    i = db.get(StockIssuance, issuance_id)
    if not i:
        raise HTTPException(status_code=404, detail="Issuance not found.")
    if i.voided_at:
        raise HTTPException(status_code=400, detail="This issuance is already voided.")
    reason = " ".join((payload.reason or "").split())[:255]
    if not reason:
        raise HTTPException(status_code=400, detail="Say why it's being voided.")
    P.ensure_open(db, i.issued_on, "a stock issuance")
    i.voided_at = datetime.utcnow()
    i.voided_by_user_id = current_user.id
    i.void_reason = reason
    db.commit()
    db.refresh(i)
    return _serialize_issuance(db, i)
