# app/api/finance/stock_issuance.py
#
# Fleet Management -> Stock Issuance: auto parts and other stock items that
# aren't fitted to a truck straight away but kept by the stock keeper.
# Stock comes in from Finance -> Expenses lines charged to "stock item"
# (cancelled expenses don't count) and goes out here, issued to a truck or
# to someone / somewhere else. Issuances are voided, never deleted.
#
# Access: fleet_management.stock_issuance (or superadmin).

from datetime import date as date_type, datetime
from decimal import Decimal

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy import func
from sqlalchemy.orm import Session

from app.core.database import get_db
from app.core.dependencies import require_role_or_module
from app.models.expense_setup import ExpenseParticular, StockIssuance
from app.models.finance_expense import FinanceExpense
from app.models.finance_expense_item import FinanceExpenseItem
from app.models.user import User
from app.models.vehicle_unit import VehicleUnit
from app.utils.user_display import display_name

router = APIRouter(prefix="/stock", tags=["Stock Issuance"])

_require_stock = require_role_or_module(roles=[], module_key="fleet_management.stock_issuance")


def _num(value) -> float:
    return float(value or 0)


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


def on_hand(db: Session, particular_id: int) -> Decimal:
    return _received(db).get(particular_id, Decimal("0")) - _issued(db).get(particular_id, Decimal("0"))


@router.get("/items")
def list_stock_items(
    db: Session = Depends(get_db),
    current_user: User = Depends(_require_stock),
):
    """Every stock item with what came in, what went out and what's left."""
    received = _received(db)
    issued = _issued(db)
    ids = set(received) | set(issued)
    query = db.query(ExpenseParticular)
    items = query.filter(
        (ExpenseParticular.is_stock_item.is_(True)) | (ExpenseParticular.id.in_(ids or [0]))
    ).order_by(ExpenseParticular.name).all()

    # Latest stock-in line per item: unit and price.
    latest = {}
    for line, exp_date, created in (
        _stock_in_query(db)
        .with_entities(FinanceExpenseItem, FinanceExpense.date, FinanceExpense.created_at)
        .order_by(FinanceExpense.created_at.desc())
        .all()
    ):
        latest.setdefault(line.particular_id, (line, exp_date or (created.date() if created else None)))

    out = []
    for p in items:
        got = received.get(p.id, Decimal("0"))
        gone = issued.get(p.id, Decimal("0"))
        line, last_date = latest.get(p.id, (None, None))
        out.append(
            {
                "id": p.id,
                "name": p.name,
                "unit": (line.unit if line else None) or p.default_unit,
                "received": _num(got),
                "issued": _num(gone),
                "on_hand": _num(got - gone),
                "last_unit_price": _num(line.unit_price) if line and line.unit_price is not None else None,
                "last_received_on": last_date,
                "is_active": bool(p.is_active),
            }
        )
    return out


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


def _serialize_issuance(db: Session, i: StockIssuance, names: dict | None = None) -> dict:
    vehicle = db.get(VehicleUnit, i.vehicle_id) if i.vehicle_id else None
    if names is None:
        ids = [x for x in (i.issued_by_user_id, i.voided_by_user_id) if x]
        names = {u.id: display_name(u) for u in db.query(User).filter(User.id.in_(ids or [0])).all()}
    return {
        "id": i.id,
        "particular_id": i.particular_id,
        "item_name": i.particular.name if i.particular else None,
        "qty": _num(i.qty),
        "vehicle_id": i.vehicle_id,
        "vehicle_plate": vehicle.plate_number if vehicle else None,
        "issued_to": i.issued_to,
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


class IssueIn(BaseModel):
    particular_id: int
    qty: float
    vehicle_id: int | None = None
    issued_to: str | None = None
    issued_on: date_type | None = None
    notes: str | None = None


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
    if payload.vehicle_id:
        if not db.get(VehicleUnit, payload.vehicle_id):
            raise HTTPException(status_code=400, detail="That truck doesn't exist.")
    elif not issued_to:
        raise HTTPException(status_code=400, detail="Pick the truck, or say who or where it's issued to.")
    left = on_hand(db, p.id)
    if qty > left:
        raise HTTPException(
            status_code=400,
            detail=f"Only {_num(left):g} {p.name} left in stock.",
        )
    issued_on = payload.issued_on or datetime.now().date()
    if issued_on > datetime.now().date():
        raise HTTPException(status_code=400, detail="The issue date can't be in the future.")
    issuance = StockIssuance(
        particular_id=p.id,
        qty=qty,
        vehicle_id=payload.vehicle_id or None,
        issued_to=issued_to,
        issued_on=issued_on,
        notes=" ".join((payload.notes or "").split())[:255] or None,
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
    i.voided_at = datetime.utcnow()
    i.voided_by_user_id = current_user.id
    i.void_reason = reason
    db.commit()
    db.refresh(i)
    return _serialize_issuance(db, i)
