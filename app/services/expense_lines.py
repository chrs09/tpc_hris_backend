# app/services/expense_lines.py
#
# Per-line charge on Finance -> Expenses: each line has its own expense
# category, what it's charged to (trip / truck / stock item / cost center)
# and the trip, truck or cost center. Defaults: the particular's category,
# then the category's charge and cost center. A line charged to stock is
# tied to a Particulars item (added on its own if it's new) so it counts
# into stock on Stock Issuance.
#
# Changes to a saved line are logged (ExpenseItemChange): Finance may fix
# a line's charge at any step, and the encoder's edits are kept too.

from decimal import Decimal

from sqlalchemy import func
from sqlalchemy.orm import Session

from app.models.expense_setup import (
    CHARGED_TO,
    ExpenseCategory,
    ExpenseCostCenter,
    ExpenseItemChange,
    ExpenseParticular,
)
from app.models.finance_expense_item import FinanceExpenseItem
from app.models.vehicle_unit import VehicleUnit

CHARGE_FIELDS = ("particular_id", "category_id", "charged_to", "cost_center_id", "vehicle_id", "trip_ref")


def _int(value):
    try:
        return int(value) if value not in (None, "") else None
    except (TypeError, ValueError):
        return None


def find_particular(db: Session, name: str | None) -> ExpenseParticular | None:
    name = " ".join((name or "").split())
    if not name:
        return None
    return (
        db.query(ExpenseParticular)
        .filter(func.lower(ExpenseParticular.name) == name.lower())
        .first()
    )


def resolve_charge(db: Session, data: dict, particulars_text: str | None) -> dict:
    """The line's charge fields from what the form sent, with defaults
    filled in and the ones that don't apply cleared."""
    particular = None
    pid = _int(data.get("particular_id"))
    if pid:
        particular = db.get(ExpenseParticular, pid)
    if particular is None:
        particular = find_particular(db, particulars_text)

    category_id = _int(data.get("category_id"))
    if category_id is None and particular is not None:
        category_id = particular.category_id
    category = db.get(ExpenseCategory, category_id) if category_id else None
    if category is None:
        category_id = None

    charged_to = data.get("charged_to") or None
    if charged_to not in CHARGED_TO:
        charged_to = None
    if charged_to is None:
        if particular is not None and particular.is_stock_item:
            charged_to = "stock_item"
        elif category is not None:
            charged_to = category.charged_to

    cost_center_id = _int(data.get("cost_center_id"))
    vehicle_id = _int(data.get("vehicle_id"))
    trip_ref = " ".join(str(data.get("trip_ref") or "").split())[:100] or None

    # A stock item has no cost center when bought: it's charged to one
    # when issued out of stock (Stock Issuance).
    if charged_to == "cost_center":
        if cost_center_id is None and "cost_center_id" not in data and category is not None:
            cost_center_id = category.cost_center_id
        if cost_center_id and not db.get(ExpenseCostCenter, cost_center_id):
            cost_center_id = None
    else:
        cost_center_id = None
    if charged_to != "truck" or (vehicle_id and not db.get(VehicleUnit, vehicle_id)):
        vehicle_id = None
    if charged_to != "trip":
        trip_ref = None

    # Stock needs an item to count against: add a new one on its own.
    if charged_to == "stock_item" and particular is None and particulars_text:
        particular = ExpenseParticular(
            name=" ".join(particulars_text.split())[:150],
            category_id=category_id,
            is_stock_item=True,
            is_active=True,
            from_expense=True,
        )
        db.add(particular)
        db.flush()
    elif charged_to == "stock_item" and particular is not None and not particular.is_stock_item:
        particular.is_stock_item = True

    return {
        "particular_id": particular.id if particular is not None else None,
        "category_id": category_id,
        "charged_to": charged_to,
        "cost_center_id": cost_center_id,
        "vehicle_id": vehicle_id,
        "trip_ref": trip_ref,
    }


def summary_category(db: Session, expense_id: int) -> str | None:
    """The expense's Category, from its lines: each line category once, in
    line order (e.g. "Supplies, Auto parts"). None when no line has one."""
    names = []
    rows = (
        db.query(ExpenseCategory.name)
        .join(FinanceExpenseItem, FinanceExpenseItem.category_id == ExpenseCategory.id)
        .filter(FinanceExpenseItem.expense_id == expense_id)
        .order_by(FinanceExpenseItem.id)
        .all()
    )
    for (name,) in rows:
        if name and name not in names:
            names.append(name)
    text = ", ".join(names)
    return (text[:97] + "...") if len(text) > 100 else (text or None)


def apply_charge(item: FinanceExpenseItem, charge: dict):
    for field in CHARGE_FIELDS:
        setattr(item, field, charge[field])


# ------------------------------ change log ------------------------------

LOG_LABELS = {
    "particulars": "Particulars",
    "qty": "Qty",
    "unit": "Unit",
    "unit_price": "Unit price",
    "category_id": "Category",
    "charged_to": "Charged to",
    "cost_center_id": "Cost center",
    "vehicle_id": "Truck",
    "trip_ref": "Trip",
}

CHARGED_TO_LABELS = {
    "trip": "Trip",
    "truck": "Truck",
    "stock_item": "Stock item",
    "cost_center": "Cost center",
}


def _show(db: Session, field: str, value) -> str | None:
    if value is None or value == "":
        return None
    if field == "category_id":
        cat = db.get(ExpenseCategory, value)
        return cat.name if cat else f"#{value}"
    if field == "cost_center_id":
        cc = db.get(ExpenseCostCenter, value)
        return cc.name if cc else f"#{value}"
    if field == "vehicle_id":
        v = db.get(VehicleUnit, value)
        return v.plate_number if v else f"#{value}"
    if field == "charged_to":
        return CHARGED_TO_LABELS.get(value, value)
    if isinstance(value, Decimal):
        return f"{value.normalize():f}"
    return str(value)[:255]


def snapshot(item: FinanceExpenseItem) -> dict:
    return {field: getattr(item, field) for field in LOG_LABELS}


def _same(a, b) -> bool:
    if isinstance(a, (Decimal, int, float)) or isinstance(b, (Decimal, int, float)):
        try:
            return Decimal(str(a)) == Decimal(str(b))
        except Exception:
            return a == b
    return (a or None) == (b or None)


def log_changes(db: Session, expense, item, before: dict | None, after: dict | None, user_id: int | None):
    """Log each field that changed on a line; before None = line added,
    after None = line removed."""
    label = ((after or before or {}).get("particulars") or "")[:255] or None
    base = dict(
        expense_id=expense.id,
        item_id=getattr(item, "id", None),
        item_label=label,
        step=expense.step,
        changed_by_user_id=user_id,
    )
    if before is None:
        db.add(ExpenseItemChange(**base, field="line", old_value=None, new_value="Added"))
        return
    if after is None:
        db.add(ExpenseItemChange(**base, field="line", old_value="Removed", new_value=None))
        return
    for field in LOG_LABELS:
        old, new = before.get(field), after.get(field)
        if _same(old, new):
            continue
        db.add(
            ExpenseItemChange(
                **base,
                field=field,
                old_value=_show(db, field, old),
                new_value=_show(db, field, new),
            )
        )


def serialize_changes(db: Session, expense_id: int, names: dict) -> list[dict]:
    rows = (
        db.query(ExpenseItemChange)
        .filter(ExpenseItemChange.expense_id == expense_id)
        .order_by(ExpenseItemChange.changed_at.desc(), ExpenseItemChange.id.desc())
        .limit(200)
        .all()
    )
    return [
        {
            "id": r.id,
            "item_label": r.item_label,
            "field": LOG_LABELS.get(r.field, "Line" if r.field == "line" else r.field),
            "old_value": r.old_value,
            "new_value": r.new_value,
            "step": r.step,
            "changed_by_name": names.get(r.changed_by_user_id),
            "changed_at": r.changed_at,
        }
        for r in rows
    ]


def change_user_ids(db: Session, expense_id: int) -> set[int]:
    return {
        uid
        for (uid,) in db.query(ExpenseItemChange.changed_by_user_id)
        .filter(ExpenseItemChange.expense_id == expense_id)
        .distinct()
        .all()
        if uid
    }


def serialize_item_charge(item: FinanceExpenseItem) -> dict:
    return {
        "particular_id": item.particular_id,
        "category_id": item.category_id,
        "category_name": item.category.name if item.category else None,
        "charged_to": item.charged_to,
        "cost_center_id": item.cost_center_id,
        "cost_center_name": item.cost_center.name if item.cost_center else None,
        "vehicle_id": item.vehicle_id,
        "vehicle_plate": item.vehicle.plate_number if item.vehicle else None,
        "trip_ref": item.trip_ref,
    }
