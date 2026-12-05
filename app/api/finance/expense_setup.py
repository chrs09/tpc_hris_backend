# app/api/finance/expense_setup.py
#
# Finance -> Expense Categories and Finance -> Cost Centers.
#
# Anyone logged in can read the active lists (the expense form needs them;
# categories are filtered to the ones the caller may use). Managing them
# needs finance.expense_categories / finance.cost_centers (or superadmin).
# Nothing is deleted -- a category or cost center that's no longer used is
# hidden, so old expenses keep it.

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy import func
from sqlalchemy.orm import Session, joinedload

from app.core.database import get_db
from app.core.dependencies import get_current_user, has_editable_grant, require_role_or_module
from app.models.expense_setup import CHARGED_TO, ExpenseCategory, ExpenseCostCenter, ExpenseParticular
from app.models.finance_expense import FinanceExpense
from app.models.user import User

router = APIRouter(prefix="/expense-setup", tags=["Expense Setup"])

CATEGORY_KEY = "finance.expense_categories"
COST_CENTER_KEY = "finance.cost_centers"

_require_categories = require_role_or_module(roles=[], module_key=CATEGORY_KEY)
_require_cost_centers = require_role_or_module(roles=[], module_key=COST_CENTER_KEY)

# Charged to trip / truck: the trip or truck carries the cost, so there's
# no cost center.
NO_COST_CENTER = {"trip", "truck"}


def _role(user: User) -> str:
    return user.role.value if hasattr(user.role, "value") else str(user.role)


def _clean_name(name: str | None, what: str) -> str:
    name = " ".join((name or "").split())
    if not name:
        raise HTTPException(status_code=400, detail=f"Enter the {what} name.")
    if len(name) > 100:
        raise HTTPException(status_code=400, detail=f"The {what} name is too long (100 characters max).")
    return name


def _clean_text(text: str | None) -> str | None:
    text = " ".join((text or "").split())
    return text[:255] or None


# ============================== COST CENTERS ==============================


class CostCenterIn(BaseModel):
    name: str | None = None
    description: str | None = None
    is_active: bool | None = None
    sort_order: int | None = None


def _cost_center_counts(db: Session) -> dict:
    return dict(
        db.query(ExpenseCategory.cost_center_id, func.count(ExpenseCategory.id))
        .filter(ExpenseCategory.cost_center_id.isnot(None))
        .group_by(ExpenseCategory.cost_center_id)
        .all()
    )


def _serialize_cost_center(cc: ExpenseCostCenter, counts: dict) -> dict:
    return {
        "id": cc.id,
        "name": cc.name,
        "description": cc.description,
        "is_active": bool(cc.is_active),
        "sort_order": cc.sort_order or 0,
        "category_count": counts.get(cc.id, 0),
    }


def _check_cost_center_unique(db: Session, name: str, exclude_id: int | None = None):
    query = db.query(ExpenseCostCenter.id).filter(func.lower(ExpenseCostCenter.name) == name.lower())
    if exclude_id:
        query = query.filter(ExpenseCostCenter.id != exclude_id)
    if query.first():
        raise HTTPException(status_code=400, detail=f'"{name}" is already a cost center.')


@router.get("/cost-centers")
def list_cost_centers(
    include_inactive: bool = False,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    query = db.query(ExpenseCostCenter)
    if not include_inactive:
        query = query.filter(ExpenseCostCenter.is_active.is_(True))
    rows = query.order_by(ExpenseCostCenter.sort_order, ExpenseCostCenter.name).all()
    counts = _cost_center_counts(db)
    return {
        "can_manage": has_editable_grant(db, current_user, [COST_CENTER_KEY]),
        "items": [_serialize_cost_center(cc, counts) for cc in rows],
    }


@router.post("/cost-centers")
def add_cost_center(
    payload: CostCenterIn,
    db: Session = Depends(get_db),
    current_user: User = Depends(_require_cost_centers),
):
    name = _clean_name(payload.name, "cost center")
    _check_cost_center_unique(db, name)
    last = db.query(func.max(ExpenseCostCenter.sort_order)).scalar() or 0
    cc = ExpenseCostCenter(
        name=name,
        description=_clean_text(payload.description),
        is_active=True if payload.is_active is None else payload.is_active,
        sort_order=last + 1,
    )
    db.add(cc)
    db.commit()
    db.refresh(cc)
    return _serialize_cost_center(cc, _cost_center_counts(db))


@router.patch("/cost-centers/{cost_center_id}")
def update_cost_center(
    cost_center_id: int,
    payload: CostCenterIn,
    db: Session = Depends(get_db),
    current_user: User = Depends(_require_cost_centers),
):
    cc = db.query(ExpenseCostCenter).filter(ExpenseCostCenter.id == cost_center_id).first()
    if not cc:
        raise HTTPException(status_code=404, detail="Cost center not found.")
    fields = payload.model_fields_set
    if "name" in fields:
        name = _clean_name(payload.name, "cost center")
        if name != cc.name:
            _check_cost_center_unique(db, name, exclude_id=cc.id)
            cc.name = name
    if "description" in fields:
        cc.description = _clean_text(payload.description)
    if payload.is_active is not None:
        cc.is_active = payload.is_active
    if payload.sort_order is not None:
        cc.sort_order = payload.sort_order
    db.commit()
    db.refresh(cc)
    return _serialize_cost_center(cc, _cost_center_counts(db))


# ============================== CATEGORIES ==============================


class CategoryIn(BaseModel):
    name: str | None = None
    description: str | None = None
    charged_to: str | None = None
    cost_center_id: int | None = None
    access_roles: list[str] | None = None
    access_user_ids: list[int] | None = None
    requires_receipt: bool | None = None
    is_active: bool | None = None
    sort_order: int | None = None


def can_use_category(category: ExpenseCategory, user: User) -> bool:
    """Both access lists empty = everyone; otherwise the caller's role or
    the caller themself must be on it. Superadmin always."""
    if _role(user) == "superadmin":
        return True
    roles = category.access_roles or []
    user_ids = category.access_user_ids or []
    if not roles and not user_ids:
        return True
    return _role(user) in roles or user.id in user_ids


def _expense_counts(db: Session) -> dict:
    return dict(
        db.query(FinanceExpense.category, func.count(FinanceExpense.id))
        .filter(FinanceExpense.category.isnot(None))
        .group_by(FinanceExpense.category)
        .all()
    )


def _user_names(db: Session, ids: set[int]) -> dict:
    if not ids:
        return {}
    users = db.query(User).options(joinedload(User.employee)).filter(User.id.in_(ids)).all()
    names = {}
    for u in users:
        emp = u.employee
        names[u.id] = f"{emp.first_name} {emp.last_name}".strip() if emp else u.username
    return names


def _serialize_category(cat: ExpenseCategory, counts: dict, names: dict) -> dict:
    user_ids = list(cat.access_user_ids or [])
    return {
        "id": cat.id,
        "name": cat.name,
        "description": cat.description,
        "charged_to": cat.charged_to,
        "cost_center_id": cat.cost_center_id,
        "cost_center_name": cat.cost_center.name if cat.cost_center else None,
        "cost_center_active": bool(cat.cost_center.is_active) if cat.cost_center else None,
        "access_roles": list(cat.access_roles or []),
        "access_users": [{"id": uid, "name": names.get(uid, f"User #{uid}")} for uid in user_ids],
        "requires_receipt": bool(cat.requires_receipt),
        "is_active": bool(cat.is_active),
        "sort_order": cat.sort_order or 0,
        "expense_count": counts.get(cat.name, 0),
    }


def _serialize_many(db: Session, cats: list[ExpenseCategory]) -> list[dict]:
    counts = _expense_counts(db)
    ids = {uid for c in cats for uid in (c.access_user_ids or [])}
    names = _user_names(db, ids)
    return [_serialize_category(c, counts, names) for c in cats]


def _check_category_unique(db: Session, name: str, exclude_id: int | None = None):
    query = db.query(ExpenseCategory.id).filter(func.lower(ExpenseCategory.name) == name.lower())
    if exclude_id:
        query = query.filter(ExpenseCategory.id != exclude_id)
    if query.first():
        raise HTTPException(status_code=400, detail=f'"{name}" is already a category.')


def _apply_charge(db: Session, cat: ExpenseCategory, charged_to: str, cost_center_id: int | None):
    if charged_to not in CHARGED_TO:
        raise HTTPException(status_code=400, detail="Pick what the category is charged to.")
    cat.charged_to = charged_to
    if charged_to in NO_COST_CENTER:
        cat.cost_center_id = None
        return
    if cost_center_id is None:
        if charged_to == "cost_center":
            raise HTTPException(status_code=400, detail="Pick the cost center.")
        cat.cost_center_id = None
        return
    if not db.query(ExpenseCostCenter.id).filter(ExpenseCostCenter.id == cost_center_id).first():
        raise HTTPException(status_code=400, detail="That cost center doesn't exist.")
    cat.cost_center_id = cost_center_id


def _clean_access(db: Session, roles: list[str] | None, user_ids: list[int] | None):
    roles = sorted({r.strip() for r in (roles or []) if r and r.strip()})
    user_ids = sorted({int(u) for u in (user_ids or [])})
    if user_ids:
        found = {uid for (uid,) in db.query(User.id).filter(User.id.in_(user_ids)).all()}
        missing = set(user_ids) - found
        if missing:
            raise HTTPException(status_code=400, detail="Some of the people picked no longer exist.")
    return roles or None, user_ids or None


@router.get("/categories")
def list_categories(
    include_inactive: bool = False,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Plain call: the active categories the caller may use (the expense
    form). include_inactive=true (category managers): every category."""
    can_manage = has_editable_grant(db, current_user, [CATEGORY_KEY])
    query = db.query(ExpenseCategory).options(joinedload(ExpenseCategory.cost_center))
    manage_view = include_inactive and can_manage
    if not manage_view:
        query = query.filter(ExpenseCategory.is_active.is_(True))
    cats = query.order_by(ExpenseCategory.sort_order, ExpenseCategory.name).all()
    if not manage_view:
        cats = [c for c in cats if can_use_category(c, current_user)]
    return {"can_manage": can_manage, "items": _serialize_many(db, cats)}


@router.post("/categories")
def add_category(
    payload: CategoryIn,
    db: Session = Depends(get_db),
    current_user: User = Depends(_require_categories),
):
    name = _clean_name(payload.name, "category")
    _check_category_unique(db, name)
    last = db.query(func.max(ExpenseCategory.sort_order)).scalar() or 0
    cat = ExpenseCategory(
        name=name,
        description=_clean_text(payload.description),
        requires_receipt=True if payload.requires_receipt is None else payload.requires_receipt,
        is_active=True if payload.is_active is None else payload.is_active,
        sort_order=last + 1,
    )
    _apply_charge(db, cat, payload.charged_to or "cost_center", payload.cost_center_id)
    cat.access_roles, cat.access_user_ids = _clean_access(db, payload.access_roles, payload.access_user_ids)
    db.add(cat)
    db.commit()
    db.refresh(cat)
    return _serialize_many(db, [cat])[0]


@router.patch("/categories/{category_id}")
def update_category(
    category_id: int,
    payload: CategoryIn,
    db: Session = Depends(get_db),
    current_user: User = Depends(_require_categories),
):
    """Renaming moves expenses already filed under the old name too."""
    cat = db.query(ExpenseCategory).filter(ExpenseCategory.id == category_id).first()
    if not cat:
        raise HTTPException(status_code=404, detail="Category not found.")
    fields = payload.model_fields_set
    if "name" in fields:
        name = _clean_name(payload.name, "category")
        if name != cat.name:
            _check_category_unique(db, name, exclude_id=cat.id)
            db.query(FinanceExpense).filter(FinanceExpense.category == cat.name).update(
                {FinanceExpense.category: name}, synchronize_session=False
            )
            cat.name = name
    if "description" in fields:
        cat.description = _clean_text(payload.description)
    if "charged_to" in fields or "cost_center_id" in fields:
        _apply_charge(
            db,
            cat,
            payload.charged_to if "charged_to" in fields else cat.charged_to,
            payload.cost_center_id if "cost_center_id" in fields else cat.cost_center_id,
        )
    if "access_roles" in fields or "access_user_ids" in fields:
        cat.access_roles, cat.access_user_ids = _clean_access(
            db,
            payload.access_roles if "access_roles" in fields else cat.access_roles,
            payload.access_user_ids if "access_user_ids" in fields else cat.access_user_ids,
        )
    if payload.requires_receipt is not None:
        cat.requires_receipt = payload.requires_receipt
    if payload.is_active is not None:
        cat.is_active = payload.is_active
    if payload.sort_order is not None:
        cat.sort_order = payload.sort_order
    db.commit()
    db.refresh(cat)
    return _serialize_many(db, [cat])[0]


# ============================== PARTICULARS ==============================

PARTICULAR_KEY = "finance.expense_particulars"
_require_particulars = require_role_or_module(roles=[], module_key=PARTICULAR_KEY)


class ParticularIn(BaseModel):
    name: str | None = None
    default_unit: str | None = None
    category_id: int | None = None
    is_stock_item: bool | None = None
    is_active: bool | None = None


def _particular_usage(db: Session) -> dict:
    from app.models.finance_expense_item import FinanceExpenseItem

    return dict(
        db.query(FinanceExpenseItem.particular_id, func.count(FinanceExpenseItem.id))
        .filter(FinanceExpenseItem.particular_id.isnot(None))
        .group_by(FinanceExpenseItem.particular_id)
        .all()
    )


def _serialize_particular(p: ExpenseParticular, usage: dict) -> dict:
    cat = p.category
    return {
        "id": p.id,
        "name": p.name,
        "default_unit": p.default_unit,
        "category_id": p.category_id,
        "category_name": cat.name if cat else None,
        # The category's defaults, so the form can fill a new line.
        "category_charged_to": cat.charged_to if cat else None,
        "category_cost_center_id": cat.cost_center_id if cat else None,
        "is_stock_item": bool(p.is_stock_item),
        "is_active": bool(p.is_active),
        "from_expense": bool(p.from_expense),
        "line_count": usage.get(p.id, 0),
    }


def _check_particular_unique(db: Session, name: str, exclude_id: int | None = None):
    query = db.query(ExpenseParticular.id).filter(func.lower(ExpenseParticular.name) == name.lower())
    if exclude_id:
        query = query.filter(ExpenseParticular.id != exclude_id)
    if query.first():
        raise HTTPException(status_code=400, detail=f'"{name}" is already on the list.')


def _clean_particular_name(name: str | None) -> str:
    name = " ".join((name or "").split())
    if not name:
        raise HTTPException(status_code=400, detail="Enter the item name.")
    if len(name) > 150:
        raise HTTPException(status_code=400, detail="The item name is too long (150 characters max).")
    return name


def _check_category(db: Session, category_id: int | None):
    if category_id is not None and not db.get(ExpenseCategory, category_id):
        raise HTTPException(status_code=400, detail="That category doesn't exist.")


@router.get("/particulars")
def list_particulars(
    include_inactive: bool = False,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Active items for the expense form's suggestions; include_inactive
    (Particulars page) lists them all."""
    query = db.query(ExpenseParticular).options(joinedload(ExpenseParticular.category))
    if not include_inactive:
        query = query.filter(ExpenseParticular.is_active.is_(True))
    rows = query.order_by(ExpenseParticular.name).all()
    usage = _particular_usage(db) if include_inactive else {}
    return {
        "can_manage": has_editable_grant(db, current_user, [PARTICULAR_KEY]),
        "items": [_serialize_particular(p, usage) for p in rows],
    }


@router.post("/particulars")
def add_particular(
    payload: ParticularIn,
    db: Session = Depends(get_db),
    current_user: User = Depends(_require_particulars),
):
    name = _clean_particular_name(payload.name)
    _check_particular_unique(db, name)
    _check_category(db, payload.category_id)
    p = ExpenseParticular(
        name=name,
        default_unit=(payload.default_unit or "").strip() or None,
        category_id=payload.category_id,
        is_stock_item=bool(payload.is_stock_item),
        is_active=True if payload.is_active is None else payload.is_active,
    )
    db.add(p)
    db.commit()
    db.refresh(p)
    return _serialize_particular(p, _particular_usage(db))


@router.patch("/particulars/{particular_id}")
def update_particular(
    particular_id: int,
    payload: ParticularIn,
    db: Session = Depends(get_db),
    current_user: User = Depends(_require_particulars),
):
    p = db.get(ExpenseParticular, particular_id)
    if not p:
        raise HTTPException(status_code=404, detail="Item not found.")
    fields = payload.model_fields_set
    if "name" in fields:
        name = _clean_particular_name(payload.name)
        if name != p.name:
            _check_particular_unique(db, name, exclude_id=p.id)
            p.name = name
    if "default_unit" in fields:
        p.default_unit = (payload.default_unit or "").strip() or None
    if "category_id" in fields:
        _check_category(db, payload.category_id)
        p.category_id = payload.category_id
    if payload.is_stock_item is not None:
        p.is_stock_item = payload.is_stock_item
    if payload.is_active is not None:
        p.is_active = payload.is_active
    # Edited by Finance: no longer "added from an expense".
    p.from_expense = False
    db.commit()
    db.refresh(p)
    return _serialize_particular(p, _particular_usage(db))


@router.get("/vehicles")
def list_vehicles(
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Active trucks for charging an expense line or issuing stock."""
    from app.models.vehicle_unit import VehicleUnit

    rows = (
        db.query(VehicleUnit)
        .filter(VehicleUnit.is_active.is_(True))
        .order_by(VehicleUnit.plate_number)
        .all()
    )
    return [
        {"id": v.id, "plate_number": v.plate_number, "unit_code": v.unit_code}
        for v in rows
    ]
