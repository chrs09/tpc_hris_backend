"""Finance -> Expense Summary: one month of spending, by category and by
cost center, trip costs against their lane budgets, and the open items
Finance still has to chase.

What counts as an expense in the month (PH dates):
- Finance expenses that Finance has received (step For payment or Paid),
  by invoice date: every line, with the line's category and charge.
  Lines bought into stock are not counted here -- stock counts when it
  is issued (below), so tires bought in bulk don't land in one month.
- Stock issued from the stock keeper (not voided), by issue date, at the
  item's average cost when issued, to the issue's cost center.
- Drivers' trip expenses that were settled (completed), by review date:
  the allowed amount of each actual line (the amount if none was set).
- Fuel requests the coordinator admin confirmed (completed), by
  confirmation date: the receipt amount.

Trip costs = the trip expenses, the fuel of trips and Finance lines
charged to a trip. The budget is the lane budget copied onto each of those
trips at dispatch.

Open exceptions are what is open right now (not only this month), so
they're never already in the totals as settled money:
- Receipts missing: Finance expenses not yet paid whose category needs a
  receipt but have none, and trip expense lines waiting for review without
  a receipt.
- Cash advances overdue: trip cash released to drivers OVERDUE_DAYS or
  more days ago and not yet liquidated.
- Expenses waiting to be received: encoded, not yet received by Finance
  (or returned to the encoder).
- Liquidations waiting for review: trip expenses sent for review.
"""

from collections import defaultdict
from datetime import date, datetime, timedelta
from decimal import Decimal

from sqlalchemy import func
from sqlalchemy.orm import Session, joinedload

from app.models.expense_setup import ExpenseCategory, ExpenseParticular, StockIssuance
from app.models.finance_expense import FinanceExpense
from app.models.finance_expense_item import FinanceExpenseItem
from app.models.fuel_request import FuelRequest
from app.models.trip_expense import TripExpense, TripExpenseLine
from app.models.trip_lane_budget import TripBudgetSnapshot
from app.services import expense_steps as steps

OVERDUE_DAYS = 7
PH_OFFSET = timedelta(hours=8)  # Asia/Manila, no daylight saving

# Trip expense line categories (app/api/trip_expenses.py CATEGORIES),
# named like the Finance expense categories where they mean the same.
TRIP_CATEGORY_LABELS = {
    "shipping": "Shipping / vessel",
    "port": "Port fees",
    "toll": "Tolls",
    "parking": "Parking",
    "fuel": "Fuel",
    "food": "Trip meals",
    "lodging": "Trip lodging",
    "parts": "Parts (trip)",
    "repair": "Repairs (trip)",
    "other": "Other trip costs",
}

TRIPS_CENTER = "Fleet operations (trips)"
TRUCKS_CENTER = "Trucks (direct)"
UNASSIGNED_CENTER = "Not assigned"
UNCATEGORIZED = "Uncategorized"


def _d(value) -> Decimal:
    return Decimal(str(value or 0))


def month_bounds(month: str | None) -> tuple[date, date]:
    """'YYYY-MM' -> (first day, first day of next month). Default: this month."""
    today = (datetime.utcnow() + PH_OFFSET).date()
    if month:
        try:
            y, m = (int(p) for p in month.split("-")[:2])
            start = date(y, m, 1)
        except (TypeError, ValueError):
            raise ValueError("Pick a month as YYYY-MM.")
    else:
        start = today.replace(day=1)
    end = date(start.year + (start.month == 12), start.month % 12 + 1, 1)
    return start, end


def _utc(d: date) -> datetime:
    """PH midnight of `d` as a naive UTC datetime (how the app stores times)."""
    return datetime(d.year, d.month, d.day) - PH_OFFSET


class _Totals:
    def __init__(self):
        self.by_category = defaultdict(Decimal)
        self.by_center = defaultdict(Decimal)
        self.total = Decimal("0")
        self.trip_cost = Decimal("0")
        # Cost per trip: ("id", trip_id), ("ref", trip ref typed on a
        # Finance line) or ("expense", trip expense id) when no trip.
        self.trips = defaultdict(Decimal)
        self.sources = defaultdict(Decimal)

    def add(self, amount, category, center, source, trip_key=None):
        amount = _d(amount)
        if not amount:
            return
        self.total += amount
        self.by_category[category or UNCATEGORIZED] += amount
        self.by_center[center or UNASSIGNED_CENTER] += amount
        self.sources[source] += amount
        if trip_key:
            self.trip_cost += amount
            self.trips[trip_key] += amount


def _finance_lines(db: Session, t: _Totals, start: date, end: date):
    day = func.coalesce(FinanceExpense.date, func.date(FinanceExpense.created_at))
    rows = (
        db.query(FinanceExpenseItem, FinanceExpense.category)
        .join(FinanceExpense, FinanceExpense.id == FinanceExpenseItem.expense_id)
        .filter(
            FinanceExpense.step.in_((steps.FOR_PAYMENT, steps.PAID)),
            func.coalesce(FinanceExpense.status, "") != "Cancelled",
            day >= start,
            day < end,
        )
        .all()
    )
    for line, expense_category in rows:
        if line.charged_to == "stock_item":
            continue  # counted when issued
        amount = line.amount
        if amount is None:
            amount = _d(line.qty) * _d(line.unit_price)
        category = line.category.name if line.category else (expense_category or None)
        trip_key = None
        if line.charged_to == "trip":
            center = TRIPS_CENTER
            trip_key = ("ref", (line.trip_ref or "").upper() or f"line-{line.id}")
        elif line.charged_to == "truck":
            center = TRUCKS_CENTER
        else:
            center = line.cost_center.name if line.cost_center else None
        t.add(amount, category, center, "finance_expenses", trip_key)


def _stock_issued(db: Session, t: _Totals, start: date, end: date):
    """Issued stock at the cost each saved on the issue (the item's average
    cost then; the current average for issues saved before that), posted
    to the issue's category and cost center."""
    from app.api.finance.stock_issuance import average_costs

    rows = (
        db.query(StockIssuance, ExpenseParticular)
        .join(ExpenseParticular, ExpenseParticular.id == StockIssuance.particular_id)
        .filter(
            StockIssuance.voided_at.is_(None),
            StockIssuance.issued_on >= start,
            StockIssuance.issued_on < end,
        )
        .all()
    )
    if not rows:
        return
    avg = average_costs(db)
    cats = {c.id: c.name for c in db.query(ExpenseCategory).all()}
    for issue, item in rows:
        unit_cost = _d(issue.unit_cost) if issue.unit_cost is not None else avg.get(item.id, Decimal("0"))
        amount = _d(issue.qty) * unit_cost
        category = cats.get(issue.category_id or item.category_id) or "Stock issued"
        if issue.cost_center is not None:
            center = issue.cost_center.name
        else:
            center = TRUCKS_CENTER if issue.vehicle_id else UNASSIGNED_CENTER
        t.add(amount, f"{category} (issued)", center, "stock_issued")


def _trip_expenses(db: Session, t: _Totals, start: date, end: date):
    rows = (
        db.query(TripExpenseLine, TripExpense.trip_id, TripExpense.id)
        .join(TripExpense, TripExpense.id == TripExpenseLine.expense_id)
        .filter(
            TripExpense.status == "completed",
            TripExpenseLine.stage == "actual",
            TripExpense.reviewed_at >= _utc(start),
            TripExpense.reviewed_at < _utc(end),
        )
        .all()
    )
    for line, trip_id, expense_id in rows:
        amount = line.allowed_amount if line.allowed_amount is not None else line.amount
        trip_key = ("id", trip_id) if trip_id else ("expense", expense_id)
        label = TRIP_CATEGORY_LABELS.get(line.category, (line.category or "").title() or None)
        t.add(amount, label, TRIPS_CENTER, "trip_expenses", trip_key)


def _fuel(db: Session, t: _Totals, start: date, end: date):
    rows = (
        db.query(FuelRequest.actual_price, FuelRequest.trip_id)
        .filter(
            FuelRequest.status == "completed",
            FuelRequest.completed_at >= _utc(start),
            FuelRequest.completed_at < _utc(end),
        )
        .all()
    )
    for price, trip_id in rows:
        if trip_id:
            t.add(price, "Fuel", TRIPS_CENTER, "fuel", ("id", trip_id))
        else:
            t.add(price, "Fuel", TRUCKS_CENTER, "fuel")


def _trip_budget(db: Session, trips: dict) -> tuple[Decimal, Decimal, int, int]:
    """Lane budgets of the trips (trip refs typed on Finance lines are
    matched by ticket number / trip code). Returns (budget, cost of the
    trips that have a budget, how many trips have one) -- so trips without
    a lane budget don't show up as over budget -- and how many different
    trips there are, a typed ref and the trip it names counting once."""
    key_to_id = {k: k[1] for k in trips if k[0] == "id"}
    refs = {k[1] for k in trips if k[0] == "ref"}
    if refs:
        from app.models.trips import Trip

        for r in (
            db.query(Trip.id, Trip.ticket_no, Trip.trip_code)
            .filter(func.upper(Trip.ticket_no).in_(refs) | func.upper(Trip.trip_code).in_(refs))
            .all()
        ):
            for ref in (r.ticket_no, r.trip_code):
                if ref and ("ref", ref.upper()) in trips:
                    key_to_id[("ref", ref.upper())] = r.id
    distinct = len(set(key_to_id.values())) + sum(1 for k in trips if k not in key_to_id)
    if not key_to_id:
        return Decimal("0"), Decimal("0"), 0, distinct
    budgets = {
        trip_id: _d(total)
        for trip_id, total in db.query(TripBudgetSnapshot.trip_id, TripBudgetSnapshot.total)
        .filter(TripBudgetSnapshot.trip_id.in_(set(key_to_id.values())))
        .all()
    }
    cost = sum((trips[k] for k, tid in key_to_id.items() if tid in budgets), Decimal("0"))
    return sum(budgets.values(), Decimal("0")), cost, len(budgets), distinct


def _exceptions(db: Session) -> list[dict]:
    now = datetime.utcnow()

    receipt_categories = (
        db.query(ExpenseCategory).filter(ExpenseCategory.requires_receipt.is_(True)).all()
    )
    need_receipt = [c.name for c in receipt_categories]
    # A line in such a category (the expense's Category comes from its lines).
    line_needs_receipt = db.query(FinanceExpenseItem.expense_id).filter(
        FinanceExpenseItem.category_id.in_([c.id for c in receipt_categories])
    )
    finance_missing = 0
    if need_receipt:
        finance_missing = (
            db.query(func.count(FinanceExpense.id))
            .filter(
                FinanceExpense.step.notin_((steps.PAID, steps.CANCELLED)),
                func.coalesce(FinanceExpense.status, "") != "Cancelled",
                func.coalesce(FinanceExpense.receipt_image_url, "") == "",
                FinanceExpense.category.in_(need_receipt)
                | FinanceExpense.id.in_(line_needs_receipt),
            )
            .scalar()
            or 0
        )
    trip_missing = (
        db.query(func.count(TripExpenseLine.id))
        .join(TripExpense, TripExpense.id == TripExpenseLine.expense_id)
        .filter(
            TripExpense.status == "for_review",
            TripExpenseLine.stage == "actual",
            func.coalesce(TripExpenseLine.receipt_url, "") == "",
        )
        .scalar()
        or 0
    )
    overdue = (
        db.query(TripExpense)
        .filter(
            TripExpense.kind == "budget",
            TripExpense.status.in_(("released", "returned")),
            TripExpense.released_at.isnot(None),
            TripExpense.released_at <= now - timedelta(days=OVERDUE_DAYS),
        )
        .all()
    )
    waiting_receive = (
        db.query(func.count(FinanceExpense.id))
        .filter(
            FinanceExpense.step.in_((steps.FOR_RECEIVING, steps.RETURNED)),
            func.coalesce(FinanceExpense.status, "") != "Cancelled",
        )
        .scalar()
        or 0
    )
    for_review = (
        db.query(func.count(TripExpense.id)).filter(TripExpense.status == "for_review").scalar() or 0
    )

    return [
        {
            "key": "receipts_missing",
            "label": "Receipts missing",
            "detail": f"{finance_missing} expense(s) not yet paid, {trip_missing} trip expense line(s) for review",
            "count": int(finance_missing) + int(trip_missing),
        },
        {
            "key": "cash_advances_overdue",
            "label": "Cash advances overdue",
            "detail": f"Trip cash released {OVERDUE_DAYS}+ days ago, not yet liquidated",
            "count": len(overdue),
            "amount": float(sum((_d(e.released_amount) for e in overdue), Decimal("0"))),
        },
        {
            "key": "waiting_receive",
            "label": "Expenses not yet received",
            "detail": "Encoded, waiting for receiving or returned to the encoder",
            "count": int(waiting_receive),
        },
        {
            "key": "liquidations_review",
            "label": "Liquidations waiting for review",
            "detail": "Trip expenses sent for review",
            "count": int(for_review),
        },
    ]


def _ranked(values: dict, total: Decimal) -> list[dict]:
    rows = sorted(values.items(), key=lambda kv: (-kv[1], kv[0]))
    return [
        {
            "name": name,
            "amount": float(amount),
            "share": float(round(amount / total * 100, 1)) if total else 0.0,
        }
        for name, amount in rows
    ]


def summary(db: Session, month: str | None) -> dict:
    start, end = month_bounds(month)
    t = _Totals()
    _finance_lines(db, t, start, end)
    _stock_issued(db, t, start, end)
    _trip_expenses(db, t, start, end)
    _fuel(db, t, start, end)

    budget, budgeted_cost, budgeted_trips, trips = _trip_budget(db, t.trips)
    exceptions = _exceptions(db)

    return {
        "month": start.strftime("%Y-%m"),
        "label": start.strftime("%B %Y"),
        "total": float(t.total),
        "sources": {k: float(v) for k, v in t.sources.items()},
        "trip": {
            "cost": float(t.trip_cost),
            "budget": float(budget),
            # Only trips with a lane budget are compared with it.
            "budgeted_cost": float(budgeted_cost),
            "over": float(budgeted_cost - budget) if budgeted_trips else None,
            "trips": trips,
            "budgeted_trips": budgeted_trips,
            "average": float(round(t.trip_cost / trips, 2)) if trips else None,
        },
        "by_category": _ranked(t.by_category, t.total),
        "by_cost_center": _ranked(t.by_center, t.total),
        "exceptions": exceptions,
        "exception_count": sum(e["count"] for e in exceptions),
        "overdue_days": OVERDUE_DAYS,
    }
