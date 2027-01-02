from datetime import datetime, timedelta
from decimal import Decimal
from typing import Optional, Any
import re
import json

from fastapi import (
    APIRouter,
    Depends,
    File,
    Form,
    HTTPException,
    Query,
    UploadFile,
)

from sqlalchemy.orm import Session

from app.core.database import get_db
from app.core.dependencies import get_current_user

from app.models.finance_expense import FinanceExpense
from app.models.finance_expense_item import FinanceExpenseItem
from app.models.user import User

from app.schemas.finance_expense import (
    FinanceExpenseResponse,
)

from app.services.file_service import FileService
from app.services.expense_ocr_service import ExpenseOCRService
from app.utils.response import api_response
from app.services.record_scope import sees_all_records
from app.utils.user_display import display_name
from app.services import closing_period as P
from app.services import expense_steps as steps
from app.services import expense_lines as lines
from pydantic import BaseModel

EXPENSE_MODULE = "finance.finance_expenses"


def _scoped(query, db: Session, user: User):
    """Org Chart -> Expenses they see: "View all" sees every expense, "Only
    what they encoded" only their own -- also for receivers (to receive
    other people's expenses, give them View all). The Finance head (pays)
    always sees all."""
    if sees_all_records(db, user, EXPENSE_MODULE):
        return query
    if steps.permissions(db, user)["pay"]:
        return query
    return query.filter(FinanceExpense.created_by_user_id == user.id)


def _get_visible_expense(db: Session, user: User, expense_id: int):
    expense = _scoped(
        db.query(FinanceExpense).filter(FinanceExpense.id == expense_id), db, user
    ).first()
    if not expense:
        raise HTTPException(status_code=404, detail="Expense not found")
    return expense


def _encoders(db: Session, expenses) -> dict:
    ids = {
        uid
        for e in expenses
        for uid in (
            e.created_by_user_id,
            getattr(e, "received_by_user_id", None),
            getattr(e, "returned_by_user_id", None),
            getattr(e, "paid_by_user_id", None),
        )
        if uid
    }
    if not ids:
        return {}
    names = {u.id: display_name(u) for u in db.query(User).filter(User.id.in_(ids))}
    # Step people's names for serialize_expense.
    for e in expenses:
        e._names = names
    return names


router = APIRouter(
    prefix="/finance/expenses",
    tags=["Finance - Expenses"],
)


# =========================================================
# CONSTANTS
# =========================================================

ALLOWED_UNITS = {
    "Piece",
    "Unit",
    "Set",
    "Box",
    "Pack",
    "Bottle",
    "Can",
    "Liter",
    "Meter",
    "Kilogram",
    "Gram",
    "Hour",
    "Day",
    "Trip",
    "Job",
    "Other",
}

ALLOWED_STATUS = {
    "Pending",
    "Paid",
    "Cancelled",
}

ALLOWED_PAYMENT_TYPES = {
    "PO",
    "Cash",
}

# =========================================================
# HELPERS
# =========================================================

def decimal_to_float(value):
    if value is None:
        return None

    if isinstance(value, Decimal):
        return float(value)

    return value

def generate_expense_number(db: Session) -> str:
    """
    Generate the next expense number.

    Example:
        EXP001
        EXP002
        EXP003
    """

    expenses = (
        db.query(FinanceExpense.expense_number)
        .filter(FinanceExpense.expense_number.isnot(None))
        .all()
    )

    max_number = 0

    for (expense_number,) in expenses:
        if not expense_number:
            continue

        match = re.fullmatch(r"EXP(\d+)", expense_number)

        if match:
            number = int(match.group(1))
            max_number = max(max_number, number)

    next_number = max_number + 1

    return f"EXP{next_number:03d}"

def calculate_posting_period(created_at: datetime) -> str:
    """
    Calculate posting period based on creation date.

    1st–15th:
        YYYY-MM-01 to YYYY-MM-15

    16th–end:
        YYYY-MM-16 to YYYY-MM-last-day
    """

    year = created_at.year
    month = created_at.month

    if created_at.day <= 15:
        return f"{year}-{month:02d}-01 to {year}-{month:02d}-15"

    if month == 12:
        next_month = datetime(year + 1, 1, 1)
    else:
        next_month = datetime(year, month + 1, 1)

    last_day = (next_month - timedelta(days=1)).day

    return (
        f"{year}-{month:02d}-16 "
        f"to {year}-{month:02d}-{last_day:02d}"
    )

def parse_expense_items(items: Optional[str]) -> list[dict[str, Any]]:
    """
    Parse expense items JSON received from the frontend.

    Expected format:

    [
        {
            "particulars": "Printer Ink",
            "qty": 2,
            "unit": "Box",
            "unit_price": 500
        },
        {
            "particulars": "Bond Paper",
            "qty": 5,
            "unit": "Pack",
            "unit_price": 200
        }
    ]
    """

    if not items:
        return []

    try:
        parsed_items = json.loads(items)
    except json.JSONDecodeError as exc:
        raise HTTPException(
            status_code=400,
            detail="Invalid expense items JSON.",
        ) from exc

    if not isinstance(parsed_items, list):
        raise HTTPException(
            status_code=400,
            detail="Expense items must be a list.",
        )

    return parsed_items

def serialize_expense(expense: FinanceExpense):
    return {
        # ==============================
        # EXPENSE INFORMATION
        # ==============================

        "id": expense.id,
        "expense_number": expense.expense_number,

        "encoded_date": expense.encoded_date,
        "posting_period": expense.posting_period,
        "invoice_date": expense.date,
        "payment_type": expense.payment_type,

        # ==============================
        # REFERENCE
        # ==============================

        "po_number": expense.po_number,
        "supplier": expense.supplier,
        "invoice_number": expense.receipt_number,

        # ==============================
        # RECEIPT / EXPENSE IMAGE
        # ==============================

        "receipt_image_url": expense.receipt_image_url,

        # ==============================
        # LEGACY ITEM DETAILS
        # ==============================
        # Kept temporarily for compatibility
        # with existing expense records.

        "qty": decimal_to_float(expense.qty),
        "unit": expense.unit,
        "particulars": expense.particulars,

        "unit_price": decimal_to_float(
            expense.unit_price
        ),

        "amount": decimal_to_float(
            expense.amount
        ),

        # ==============================
        # EXPENSE ITEMS
        # ==============================

        "items": [
            {
                "id": item.id,
                "expense_id": item.expense_id,
                "particulars": item.particulars,
                "qty": decimal_to_float(item.qty),
                "unit": item.unit,
                "unit_price": decimal_to_float(
                    item.unit_price
                ),
                "amount": decimal_to_float(
                    item.amount
                ),
                # Per-line category and charge (app/services/expense_lines.py).
                **lines.serialize_item_charge(item),
            }
            for item in expense.items
        ],
        # Line changes after saving (detail endpoint only).
        "item_changes": getattr(expense, "_item_changes", None),

        # ==============================
        # ASSIGNMENT
        # ==============================

        "responsible": expense.responsible,
        "additional_details": expense.additional_details,
        "requested_by": expense.requested_by,
        "received_by": expense.received_by,

        # ==============================
        # ACCOUNTING
        # ==============================

        "category": expense.category,
        "account": expense.account,
        "notes": expense.notes,

        # ==============================
        # COUNTERING
        # ==============================

        "date_countered": expense.date_countered,
        "counter_number": expense.counter_number,

        # ==============================
        # PAYMENT
        # ==============================

        "date_paid": expense.date_paid,
        "bank": expense.bank,
        "check_number": expense.check_number,

        "check_amount": decimal_to_float(
            expense.check_amount
        ),

        "receipt_number_2": expense.receipt_number_2,

        # ==============================
        # ACCOUNTS PAYABLE
        # ==============================

        "status": expense.status,

        "ap": decimal_to_float(
            expense.ap
        ),

        "remarks": expense.remarks,

        # ==============================
        # AUDIT
        # ==============================

        # Steps: Create -> Receive -> Pay.
        "step": expense.step,
        "step_label": steps.STEP_LABELS.get(expense.step, expense.step),
        "received_by_name": getattr(expense, "_names", {}).get(expense.received_by_user_id),
        "received_at": expense.received_at,
        "returned_reason": expense.returned_reason,
        "returned_by_name": getattr(expense, "_names", {}).get(expense.returned_by_user_id),
        "returned_at": expense.returned_at,
        "paid_by_name": getattr(expense, "_names", {}).get(expense.paid_by_user_id),
        "paid_at": expense.paid_at,

        "created_by_user_id": expense.created_by_user_id,
        # Encoded By (filled in by the list / detail endpoints).
        "created_by_name": getattr(expense, "_created_by_name", None),
        "updated_by_user_id": expense.updated_by_user_id,

        "created_at": expense.created_at,
        "updated_at": expense.updated_at,
    }

def validate_unit(unit: Optional[str]):
    if unit and unit not in ALLOWED_UNITS:
        raise HTTPException(
            status_code=400,
            detail=f"Invalid unit. Allowed units: {', '.join(sorted(ALLOWED_UNITS))}",
        )


def validate_status(status: Optional[str]):
    if status and status not in ALLOWED_STATUS:
        raise HTTPException(
            status_code=400,
            detail=(
                "Invalid status. "
                "Allowed statuses: Pending, Paid, Cancelled"
            ),
        )

def validate_payment_type(payment_type: Optional[str]):
    if payment_type and payment_type not in ALLOWED_PAYMENT_TYPES:
        raise HTTPException(
            status_code=400,
            detail=(
                "Invalid payment type. "
                "Allowed payment types: PO, Cash"
            ),
        )


def calculate_amount(
    qty,
    unit_price,
):
    if qty is None or unit_price is None:
        return None

    return Decimal(str(qty)) * Decimal(str(unit_price))


# =========================================================
# GET ALL EXPENSES
# =========================================================

@router.get("/")
def get_expenses(
    search: Optional[str] = Query(None),
    supplier: Optional[str] = Query(None),
    category: Optional[str] = Query(None),
    status: Optional[str] = Query(None),
    account: Optional[str] = Query(None),
    step: Optional[str] = Query(None),

    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    query = _scoped(db.query(FinanceExpense), db, current_user)
    if step:
        query = query.filter(FinanceExpense.step == step)

    if search:
        search_value = f"%{search.strip()}%"

        query = query.filter(
            (
                FinanceExpense.receipt_number.ilike(
                    search_value
                )
                |
                FinanceExpense.supplier.ilike(
                    search_value
                )
                |
                FinanceExpense.particulars.ilike(
                    search_value
                )
                |
                FinanceExpense.po_number.ilike(
                    search_value
                )
                |
                FinanceExpense.responsible.ilike(
                    search_value
                )
            )
        )

    if supplier:
        query = query.filter(
            FinanceExpense.supplier == supplier
        )

    if category:
        # The expense's Category, or any line in that category.
        from app.models.expense_setup import ExpenseCategory

        line_match = (
            db.query(FinanceExpenseItem.expense_id)
            .join(ExpenseCategory, ExpenseCategory.id == FinanceExpenseItem.category_id)
            .filter(ExpenseCategory.name == category)
        )
        query = query.filter(
            (FinanceExpense.category == category)
            | FinanceExpense.id.in_(line_match)
        )

    if status:
        query = query.filter(
            FinanceExpense.status == status
        )

    if account:
        query = query.filter(
            FinanceExpense.account == account
        )

    expenses = (
        query
        .order_by(
            FinanceExpense.date.desc(),
            FinanceExpense.id.desc(),
        )
        .all()
    )

    names = _encoders(db, expenses)
    for expense in expenses:
        expense._created_by_name = names.get(expense.created_by_user_id)
    response = [
        serialize_expense(expense)
        for expense in expenses
    ]

    return api_response(response)



@router.post("/ocr")
async def extract_expense_receipt(
    receipt_image: UploadFile = File(...),
    current_user: User = Depends(get_current_user),
):
    """
    Extract text from an uploaded expense receipt.

    This endpoint does NOT create an expense.
    It only performs OCR and returns the detected text.
    """

    allowed_types = {
        "image/jpeg",
        "image/png",
        "image/webp",
    }

    if receipt_image.content_type not in allowed_types:
        raise HTTPException(
            status_code=400,
            detail=(
                "Unsupported receipt image format. "
                "Allowed formats: JPEG, PNG, WebP."
            ),
        )

    file_bytes = await receipt_image.read()

    if not file_bytes:
        raise HTTPException(
            status_code=400,
            detail="Uploaded receipt image is empty.",
        )

    try:
        ocr_service = ExpenseOCRService()

        extraction = ocr_service.extract_receipt(file_bytes)

        return {
            "success": True,
            **extraction,
        }

    except Exception as exc:
        raise HTTPException(
            status_code=500,
            detail=f"Failed to process receipt image: {str(exc)}",
        ) from exc


def _attach_item_changes(db: Session, expense):
    """Line changes for the detail view, with who made them."""
    ids = lines.change_user_ids(db, expense.id)
    names = {}
    if ids:
        for u in db.query(User).filter(User.id.in_(ids)).all():
            names[u.id] = display_name(u)
    expense._item_changes = lines.serialize_changes(db, expense.id, names)


# =========================================================
# GET EXPENSE DETAIL
# =========================================================

@router.get("/{expense_id}")
def get_expense(
    expense_id: int,

    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    expense = _get_visible_expense(db, current_user, expense_id)
    expense._created_by_name = _encoders(db, [expense]).get(expense.created_by_user_id)
    _attach_item_changes(db, expense)

    return api_response(
        serialize_expense(expense)
    )


# =========================================================
# CLOSED MONTHS (app/services/closing_period.py)
# =========================================================

DETAIL_FIELDS = (
    "date", "payment_type", "po_number", "supplier", "receipt_number", "qty", "unit",
    "particulars", "unit_price", "responsible", "additional_details", "requested_by",
    "received_by", "account", "notes", "receipt_image_url",
)
PAYMENT_FIELDS = ("date_paid", "bank", "check_number", "check_amount", "receipt_number_2", "ap")


def _plain(value):
    """Comparable: 5, 5.0 and Decimal("5.00") are the same, "" is None."""
    if isinstance(value, (int, float, Decimal)) and not isinstance(value, bool):
        return round(float(value), 2)
    return value if value != "" else None


def _booked(db: Session, expense: FinanceExpense) -> dict:
    """What a closed month protects: the details with the lines, by the
    expense's date; the payment, by the date paid."""
    rows = (
        db.query(FinanceExpenseItem)
        .filter(FinanceExpenseItem.expense_id == expense.id)
        .order_by(FinanceExpenseItem.id)
        .all()
    )
    return {
        "details": (
            [_plain(getattr(expense, f)) for f in DETAIL_FIELDS],
            expense.status == "Cancelled",
            [(i.id, {k: _plain(v) for k, v in lines.snapshot(i).items()}) for i in rows],
        ),
        "payment": [_plain(getattr(expense, f)) for f in PAYMENT_FIELDS],
        "day": expense.date or expense.created_at,
        "paid_day": expense.date_paid,
    }


def _ensure_months_open(db: Session, before: dict, after: dict) -> None:
    """Changed details: neither the old nor the new date in a closed month.
    Same for the payment -- so a bill from a closed month can still be paid
    with a payment date in an open one."""
    for part, day in (("details", "day"), ("payment", "paid_day")):
        if before[part] != after[part]:
            P.ensure_open(db, before[day], "an expense")
            P.ensure_open(db, after[day], "an expense")


# =========================================================
# CREATE EXPENSE
# =========================================================

@router.post("/", status_code=201)
async def create_expense(
    date: Optional[str] = Form(None),

    payment_type: Optional[str] = Form("PO"),

    po_number: Optional[str] = Form(None),
    supplier: Optional[str] = Form(None),
    invoice_number: Optional[str] = Form(None),
    items: Optional[str] = Form(None),

    qty: Optional[float] = Form(1),
    unit: Optional[str] = Form("Piece"),
    particulars: Optional[str] = Form(None),
    unit_price: Optional[float] = Form(None),

    responsible: Optional[str] = Form(None),
    additional_details: Optional[str] = Form(None),
    requested_by: Optional[str] = Form(None),
    received_by: Optional[str] = Form(None),

    category: Optional[str] = Form(None),
    account: Optional[str] = Form(None),
    notes: Optional[str] = Form(None),

    date_countered: Optional[str] = Form(None),
    counter_number: Optional[str] = Form(None),

    date_paid: Optional[str] = Form(None),
    bank: Optional[str] = Form(None),
    check_number: Optional[str] = Form(None),
    check_amount: Optional[float] = Form(None),
    receipt_number_2: Optional[str] = Form(None),

    status: Optional[str] = Form("Pending"),
    ap: Optional[float] = Form(None),
    remarks: Optional[str] = Form(None),

    receipt_image: Optional[UploadFile] = File(None),

    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    perms = steps.permissions(db, current_user)
    if not perms["create"]:
        raise HTTPException(
            status_code=403,
            detail="You need Finance → Expenses → Create on the Org Chart to add an expense.",
        )
    # Countering / payment / AP come at the Pay step.
    if not perms["superadmin"]:
        date_countered = counter_number = date_paid = bank = None
        check_number = receipt_number_2 = remarks = None
        check_amount = ap = None
        status = "Pending"

    # -----------------------------------------
    # VALIDATION
    # -----------------------------------------

    validate_unit(unit)
    validate_payment_type(payment_type)
    validate_status(status)

    # -----------------------------------------
    # PARSE DATES
    # -----------------------------------------

    parsed_date = None

    if date:
        try:
            parsed_date = datetime.strptime(
                date,
                "%Y-%m-%d",
            ).date()

        except ValueError:
            raise HTTPException(
                status_code=400,
                detail="Invalid date format. Use YYYY-MM-DD",
            )

    parsed_date_countered = None

    if date_countered:
        try:
            parsed_date_countered = datetime.strptime(
                date_countered,
                "%Y-%m-%d",
            ).date()

        except ValueError:
            raise HTTPException(
                status_code=400,
                detail="Invalid date_countered format. Use YYYY-MM-DD",
            )

    parsed_date_paid = None

    if date_paid:
        try:
            parsed_date_paid = datetime.strptime(
                date_paid,
                "%Y-%m-%d",
            ).date()

        except ValueError:
            raise HTTPException(
                status_code=400,
                detail="Invalid date_paid format. Use YYYY-MM-DD",
            )

    P.ensure_open(db, parsed_date, "an expense")
    P.ensure_open(db, parsed_date_paid, "an expense payment")

    # -----------------------------------------
    # CALCULATE AMOUNT
    # -----------------------------------------

    amount = calculate_amount(
        qty,
        unit_price,
    )

    # -----------------------------------------
    # CREATE EXPENSE
    # -----------------------------------------

    expense_number = generate_expense_number(db)

    created_at = datetime.utcnow()

    posting_period = calculate_posting_period(
        created_at
    )

    expense_items = parse_expense_items(items)

    expense = FinanceExpense(
        expense_number=expense_number,

        encoded_date=created_at,
        created_at=created_at,

        payment_type=payment_type or "PO",

        posting_period=posting_period,

        date=parsed_date,

        po_number=po_number,

        supplier=supplier,

        receipt_number=invoice_number,

        qty=qty,

        unit=unit,

        particulars=particulars,

        unit_price=unit_price,

        amount=amount,

        responsible=responsible,

        additional_details=additional_details,

        requested_by=requested_by,

        received_by=received_by,

        category=category,

        account=account,

        notes=notes,

        date_countered=parsed_date_countered,

        counter_number=counter_number,

        date_paid=parsed_date_paid,

        bank=bank,

        check_number=check_number,

        check_amount=check_amount,

        receipt_number_2=receipt_number_2,

        status=status or "Pending",

        ap=ap,

        remarks=remarks,

        created_by_user_id=current_user.id,

        updated_by_user_id=current_user.id,

        step=steps.FOR_RECEIVING,
    )

    db.add(expense)
    db.flush()

    # -----------------------------------------
    # RECEIPT IMAGE
    # -----------------------------------------

    if receipt_image:
        file_service = FileService()

        file_url = file_service.upload(
            receipt_image,
            f"finance/{expense.id}",
        )

        expense.receipt_image_url = file_url

    db.commit()
    db.refresh(expense)

    # -----------------------------------------
    # CREATE EXPENSE ITEMS
    # -----------------------------------------

    for item in expense_items:
        particulars = item.get("particulars")

        if not particulars:
            continue

        qty = Decimal(str(item.get("qty") or 1))
        unit = item.get("unit")
        unit_price = item.get("unit_price")

        if unit_price is not None:
            unit_price = Decimal(str(unit_price))
            amount = qty * unit_price
        else:
            amount = None

        expense_item = FinanceExpenseItem(
            expense_id=expense.id,
            particulars=particulars,
            qty=qty,
            unit=unit,
            unit_price=unit_price,
            amount=amount,
            **lines.resolve_charge(db, item, particulars),
        )

        db.add(expense_item)

    # Category: from the lines' own categories (no field on the form).
    db.flush()
    expense.category = lines.summary_category(db, expense.id) or expense.category

    db.commit()
    db.refresh(expense)

    return api_response(
        serialize_expense(expense)
    )


# =========================================================
# UPDATE EXPENSE
# =========================================================

@router.patch("/{expense_id}")
async def update_expense(
    expense_id: int,

    date: Optional[str] = Form(None),

    payment_type: Optional[str] = Form(None),

    po_number: Optional[str] = Form(None),
    supplier: Optional[str] = Form(None),
    invoice_number: Optional[str] = Form(None),
    items: Optional[str] = Form(None),

    # Legacy item fields
    # Kept temporarily for backward compatibility.
    qty: Optional[float] = Form(None),
    unit: Optional[str] = Form(None),
    particulars: Optional[str] = Form(None),
    unit_price: Optional[float] = Form(None),

    responsible: Optional[str] = Form(None),
    additional_details: Optional[str] = Form(None),
    requested_by: Optional[str] = Form(None),
    received_by: Optional[str] = Form(None),

    category: Optional[str] = Form(None),
    account: Optional[str] = Form(None),
    notes: Optional[str] = Form(None),

    date_countered: Optional[str] = Form(None),
    counter_number: Optional[str] = Form(None),

    date_paid: Optional[str] = Form(None),
    bank: Optional[str] = Form(None),
    check_number: Optional[str] = Form(None),
    check_amount: Optional[float] = Form(None),
    receipt_number_2: Optional[str] = Form(None),

    status: Optional[str] = Form(None),
    ap: Optional[float] = Form(None),
    remarks: Optional[str] = Form(None),

    receipt_image: Optional[UploadFile] = File(None),

    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    expense = _get_visible_expense(db, current_user, expense_id)
    booked = _booked(db, expense)

    # Steps: the details (first box) while it's being created / received
    # -- by the encoder (Create) or the receiver; countering / payment / AP
    # at For payment by the Finance head. Superadmin: anything.
    perms = steps.permissions(db, current_user)
    # Finance (Receive or Pay) may fix a line's category / charge at any
    # step; only those fields change and each change is logged.
    charges_only = False
    if not perms["superadmin"]:
        in_receiving = expense.step in (steps.FOR_RECEIVING, steps.RETURNED)
        can_details = in_receiving and (perms["create"] or perms["receive"])
        can_payment = expense.step == steps.FOR_PAYMENT and perms["pay"]
        can_fix_charges = perms["receive"] or perms["pay"]
        if not (can_details or can_payment or can_fix_charges):
            raise HTTPException(
                status_code=403,
                detail=f"This expense is {steps.STEP_LABELS.get(expense.step, expense.step).lower()} "
                "-- it can't be changed at this step.",
            )
        if not can_details:
            charges_only = can_fix_charges and items is not None
            if not charges_only:
                items = None
            date = payment_type = po_number = supplier = invoice_number = None
            qty = unit = particulars = unit_price = None
            responsible = additional_details = requested_by = received_by = None
            category = account = notes = None
            receipt_image = None
        if not can_payment:
            date_countered = counter_number = date_paid = bank = None
            check_number = receipt_number_2 = remarks = None
            check_amount = ap = None
        # Paid / cancelled only through the steps.
        status = None

    # Parse items only when the frontend
    # actually sends the items field.
    expense_items = (
        parse_expense_items(items)
        if items is not None
        else None
    )

    validate_unit(unit)
    validate_status(status)
    validate_payment_type(payment_type)

    # -----------------------------------------
    # BASIC FIELDS
    # -----------------------------------------

    if date is not None:
        try:
            expense.date = datetime.strptime(
                date,
                "%Y-%m-%d",
            ).date()

        except ValueError:
            raise HTTPException(
                status_code=400,
                detail="Invalid date format. Use YYYY-MM-DD",
            )
    
    if payment_type is not None:
        expense.payment_type = payment_type

        if payment_type == "Cash":
            expense.po_number = None

            expense.date_countered = None
            expense.counter_number = None

            expense.date_paid = None
            expense.bank = None
            expense.check_number = None
            expense.check_amount = None
            expense.receipt_number_2 = None

            expense.ap = None

    if po_number is not None:
        expense.po_number = po_number

    if supplier is not None:
        expense.supplier = supplier

    if invoice_number is not None:
        expense.receipt_number = invoice_number

    # -----------------------------------------
    # LEGACY ITEM FIELDS
    # -----------------------------------------

    # These remain temporarily for backward
    # compatibility with existing records.

    if qty is not None:
        expense.qty = qty

    if unit is not None:
        expense.unit = unit

    if particulars is not None:
        expense.particulars = particulars

    if unit_price is not None:
        expense.unit_price = unit_price

    if qty is not None or unit_price is not None:
        expense.amount = calculate_amount(
            expense.qty,
            expense.unit_price,
        )

    # -----------------------------------------
    # ASSIGNMENT
    # -----------------------------------------

    if responsible is not None:
        expense.responsible = responsible

    if additional_details is not None:
        expense.additional_details = additional_details

    if requested_by is not None:
        expense.requested_by = requested_by

    if received_by is not None:
        expense.received_by = received_by

    # -----------------------------------------
    # ACCOUNTING
    # -----------------------------------------

    if category is not None:
        expense.category = category

    if account is not None:
        expense.account = account

    if notes is not None:
        expense.notes = notes

    # -----------------------------------------
    # COUNTERING
    # -----------------------------------------

    if date_countered is not None:
        try:
            expense.date_countered = datetime.strptime(
                date_countered,
                "%Y-%m-%d",
            ).date()

        except ValueError:
            raise HTTPException(
                status_code=400,
                detail=(
                    "Invalid date_countered format. "
                    "Use YYYY-MM-DD"
                ),
            )

    if counter_number is not None:
        expense.counter_number = counter_number

    # -----------------------------------------
    # PAYMENT
    # -----------------------------------------

    if date_paid is not None:
        try:
            expense.date_paid = datetime.strptime(
                date_paid,
                "%Y-%m-%d",
            ).date()

        except ValueError:
            raise HTTPException(
                status_code=400,
                detail=(
                    "Invalid date_paid format. "
                    "Use YYYY-MM-DD"
                ),
            )

    if bank is not None:
        expense.bank = bank

    if check_number is not None:
        expense.check_number = check_number

    if check_amount is not None:
        expense.check_amount = check_amount

    if receipt_number_2 is not None:
        expense.receipt_number_2 = receipt_number_2

    # -----------------------------------------
    # ACCOUNTS PAYABLE
    # -----------------------------------------

    if status is not None:
        expense.status = status

    if ap is not None:
        expense.ap = ap

    if remarks is not None:
        expense.remarks = remarks

    # -----------------------------------------
    # RECEIPT IMAGE
    # -----------------------------------------

    if receipt_image:
        file_service = FileService()

        file_url = file_service.upload(
            receipt_image,
            f"finance/{expense.id}",
        )

        expense.receipt_image_url = file_url

    # -----------------------------------------
    # EXPENSE ITEMS
    # -----------------------------------------

    if expense_items is not None:

        existing_items = {
            item.id: item
            for item in expense.items
        }

        incoming_item_ids = set()

        for item_data in expense_items:
            item_id = item_data.get("id")

            item_particulars = item_data.get(
                "particulars"
            )

            # Ignore incomplete rows.
            if not item_particulars:
                continue

            item_qty = Decimal(
                str(
                    item_data.get("qty")
                    or 1
                )
            )

            item_unit = item_data.get("unit")

            item_unit_price = item_data.get(
                "unit_price"
            )

            # -----------------------------------------
            # UPDATE EXISTING ITEM
            # -----------------------------------------

            if (
                item_id is not None
                and item_id in existing_items
            ):
                expense_item = existing_items[item_id]
                before = lines.snapshot(expense_item)
                incoming_item_ids.add(item_id)

                if charges_only:
                    lines.apply_charge(
                        expense_item,
                        lines.resolve_charge(db, item_data, expense_item.particulars),
                    )
                    lines.log_changes(
                        db, expense, expense_item, before,
                        lines.snapshot(expense_item), current_user.id,
                    )
                    continue

                # Preserve existing price when the
                # frontend doesn't provide one.
                if item_unit_price is None:
                    item_unit_price = (
                        expense_item.unit_price
                    )
                else:
                    item_unit_price = Decimal(
                        str(item_unit_price)
                    )

                if item_unit_price is not None:
                    item_amount = (
                        item_qty * item_unit_price
                    )
                else:
                    item_amount = None

                expense_item.particulars = (
                    item_particulars
                )

                expense_item.qty = item_qty
                expense_item.unit = item_unit
                expense_item.unit_price = (
                    item_unit_price
                )
                expense_item.amount = (
                    item_amount
                )
                lines.apply_charge(
                    expense_item,
                    lines.resolve_charge(db, item_data, item_particulars),
                )
                lines.log_changes(
                    db, expense, expense_item, before,
                    lines.snapshot(expense_item), current_user.id,
                )

            # -----------------------------------------
            # CREATE NEW ITEM
            # -----------------------------------------

            elif charges_only:
                # Fixing charges only: no new lines.
                continue

            else:
                if item_unit_price is not None:
                    item_unit_price = Decimal(
                        str(item_unit_price)
                    )

                    item_amount = (
                        item_qty * item_unit_price
                    )
                else:
                    item_amount = None

                expense_item = FinanceExpenseItem(
                    expense_id=expense.id,
                    particulars=item_particulars,
                    qty=item_qty,
                    unit=item_unit,
                    unit_price=item_unit_price,
                    amount=item_amount,
                    **lines.resolve_charge(db, item_data, item_particulars),
                )

                db.add(expense_item)
                db.flush()
                lines.log_changes(
                    db, expense, expense_item, None,
                    lines.snapshot(expense_item), current_user.id,
                )

        # -----------------------------------------
        # DELETE REMOVED ITEMS
        # -----------------------------------------

        for (
            item_id,
            existing_item,
        ) in existing_items.items():

            if item_id not in incoming_item_ids and not charges_only:
                lines.log_changes(
                    db, expense, existing_item,
                    lines.snapshot(existing_item), None, current_user.id,
                )
                db.delete(existing_item)

    # -----------------------------------------
    # AUDIT
    # -----------------------------------------

    expense.updated_by_user_id = (
        current_user.id
    )

    expense.updated_at = datetime.utcnow()

    # Category: from the lines' own categories (no field on the form).
    db.flush()
    _ensure_months_open(db, booked, _booked(db, expense))
    expense.category = lines.summary_category(db, expense.id) or expense.category

    db.commit()
    db.refresh(expense)
    _attach_item_changes(db, expense)

    return api_response(
        serialize_expense(expense)
    )

# =========================================================
# DELETE EXPENSE
# =========================================================

@router.delete("/{expense_id}")
def delete_expense(
    expense_id: int,

    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    expense = _get_visible_expense(db, current_user, expense_id)
    perms = steps.permissions(db, current_user)
    if not perms["superadmin"] and not (
        perms["create"] and expense.step in (steps.FOR_RECEIVING, steps.RETURNED)
    ):
        raise HTTPException(
            status_code=403, detail="Only an expense not received yet can be deleted."
        )
    P.ensure_open(db, expense.date or expense.created_at, "an expense")
    P.ensure_open(db, expense.date_paid, "an expense payment")

    db.delete(expense)
    db.commit()

    return api_response(
        {
            "message": "Expense deleted successfully"
        }
    )


# =========================================================
# STEPS: Create -> Receive -> Pay (app/services/expense_steps.py)
# =========================================================


@router.get("/steps/permissions")
def expense_step_permissions(
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """What the caller can do: create, receive, pay (Finance head), superadmin."""
    return api_response(steps.permissions(db, current_user))


class ReturnIn(BaseModel):
    reason: str


def _step_expense(db: Session, user: User, expense_id: int, allowed: tuple, what: str):
    expense = _get_visible_expense(db, user, expense_id)
    if expense.step not in allowed:
        raise HTTPException(
            status_code=400,
            detail=f"This expense is {steps.STEP_LABELS.get(expense.step, expense.step).lower()} "
            f"-- it can't be {what} now.",
        )
    return expense


def _done(db: Session, expense: FinanceExpense):
    db.commit()
    db.refresh(expense)
    expense._created_by_name = _encoders(db, [expense]).get(expense.created_by_user_id)
    return api_response(serialize_expense(expense))


@router.post("/{expense_id}/receive")
def receive_expense(
    expense_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Receive: confirm the expense -- it goes to For payment."""
    if not steps.permissions(db, current_user)["receive"]:
        raise HTTPException(
            status_code=403, detail="You need Finance → Expenses → Receive on the Org Chart."
        )
    expense = _step_expense(db, current_user, expense_id, (steps.FOR_RECEIVING,), "received")
    expense.step = steps.FOR_PAYMENT
    expense.received_by_user_id = current_user.id
    expense.received_at = datetime.utcnow()
    expense.updated_by_user_id = current_user.id
    return _done(db, expense)


@router.post("/{expense_id}/return")
def return_expense(
    expense_id: int,
    payload: ReturnIn,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Receive: send it back to the encoder to fix, with the reason."""
    reason = (payload.reason or "").strip()
    if not reason:
        raise HTTPException(status_code=400, detail="Say what needs fixing.")
    if not steps.permissions(db, current_user)["receive"]:
        raise HTTPException(
            status_code=403, detail="You need Finance → Expenses → Receive on the Org Chart."
        )
    expense = _step_expense(db, current_user, expense_id, (steps.FOR_RECEIVING,), "returned")
    # It couldn't be fixed in a closed month.
    P.ensure_open(db, expense.date or expense.created_at, "an expense")
    expense.step = steps.RETURNED
    expense.returned_reason = reason[:2000]
    expense.returned_by_user_id = current_user.id
    expense.returned_at = datetime.utcnow()
    expense.updated_by_user_id = current_user.id
    return _done(db, expense)


@router.post("/{expense_id}/resubmit")
def resubmit_expense(
    expense_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Create: a returned expense, fixed, goes back for receiving."""
    perms = steps.permissions(db, current_user)
    if not perms["create"]:
        raise HTTPException(
            status_code=403, detail="You need Finance → Expenses → Create on the Org Chart."
        )
    expense = _step_expense(db, current_user, expense_id, (steps.RETURNED,), "sent again")
    expense.step = steps.FOR_RECEIVING
    expense.updated_by_user_id = current_user.id
    return _done(db, expense)


@router.post("/{expense_id}/pay")
def pay_expense(
    expense_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Pay (Finance head / superadmin): mark a received expense paid.
    Countering / payment details are saved first with Save Changes."""
    if not steps.permissions(db, current_user)["pay"]:
        raise HTTPException(
            status_code=403, detail="Only the Finance head or superadmin can pay an expense."
        )
    expense = _step_expense(db, current_user, expense_id, (steps.FOR_PAYMENT,), "paid")
    now = datetime.utcnow()
    expense.step = steps.PAID
    expense.status = "Paid"
    expense.paid_by_user_id = current_user.id
    expense.paid_at = now
    if not expense.date_paid:
        expense.date_paid = (now + timedelta(hours=8)).date()
    P.ensure_open(db, expense.date_paid, "an expense payment")
    expense.updated_by_user_id = current_user.id
    return _done(db, expense)

