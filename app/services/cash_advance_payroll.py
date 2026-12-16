"""Connects cash advance balances to payroll.

Each approved cash advance (including opening balances) is paid down by
its per-pay amount every payroll cutoff. The amount is suggested to
payroll (see `payroll_suggestions`) and becomes real when the payslip is
generated (see `apply_payroll_deduction`), as CashAdvanceDeductionLog
entries tagged with that cutoff -- so a request's balance is still just
approved amount minus its logs, and regenerating the same cutoff
replaces that cutoff's entries instead of deducting twice.

Two or more advances: they're paid in order -- opening (beginning)
balances first, then the oldest approved. When the cutoff's deduction is
less than their scheduled amounts together, it all goes to the first one
(up to what it owes) before the next gets anything.

Each payslip is "as of" its cutoff: only advances released (or, if not
released yet, approved) on or before the cutoff's last day are deducted
there -- one released after that, even before payday, starts with the
next cutoff (opening balances always count). The balance it shows
(balance_before) counts only what was paid before this cutoff: earlier
cutoffs' deductions, payments recorded by hand up to the cutoff's last
day, and adjustments (corrections of the debt) -- never a later
cutoff's deduction, so regenerating an older payslip doesn't change it.
"""

from collections import defaultdict
from datetime import date
from decimal import ROUND_HALF_UP, Decimal

from sqlalchemy import or_
from sqlalchemy.orm import Session

from app.models.cash_advance_deduction_log import CashAdvanceDeductionLog
from app.models.cash_advance_request import CashAdvanceRequest
from app.models.user import User
from app.utils.timezone import utc_to_ph

CENT = Decimal("0.01")


def _money(value) -> Decimal:
    return Decimal(str(value or 0)).quantize(CENT, rounding=ROUND_HALF_UP)


def is_opening_balance(req: CashAdvanceRequest) -> bool:
    """Carried over from before this system (Outstanding Balances -> opening
    balance): the oldest debt, whenever it was entered."""
    return (
        req.deduction_option_id is None
        and not req.terms_accepted
        and req.approved_by_user_id is not None
        and req.approved_by_user_id == req.requested_by_user_id
    )


def _payment_order(req: CashAdvanceRequest):
    """Opening balances first, then the oldest approved."""
    return (0 if is_opening_balance(req) else 1, req.approved_at or req.created_at, req.id)


def _cutoff_bounds(cutoff_period: str | None) -> tuple[date | None, date | None]:
    """'2026-11-16_2026-11-30' -> (Nov 16, Nov 30); (None, None) if unreadable."""
    try:
        start, end = (cutoff_period or "").split("_")[:2]
        return date.fromisoformat(start[:10]), date.fromisoformat(end[:10])
    except ValueError:
        return None, None


def _ph_day(value) -> date | None:
    return utc_to_ph(value).date() if value else None


def _in_cutoff(req: CashAdvanceRequest, end: date | None) -> bool:
    """Released (or approved) by the cutoff's last day. Opening balances
    are old debt and always count."""
    if end is None or is_opening_balance(req):
        return True
    day = _ph_day(req.released_at or req.approved_at or req.created_at)
    return day is None or day <= end


def _approved_requests(
    db: Session, employee_ids: list[int], cutoff_period: str | None = None
) -> dict[int, list]:
    """Approved requests per employee in the order they're paid down:
    opening (beginning) balances first, then oldest approved first.
    Matches on the request's employee, or -- for a request filed before
    employee_id was recorded -- on the filer's linked employee. With a
    cutoff_period, only advances that belong to that cutoff (_in_cutoff)."""
    if not employee_ids:
        return {}
    user_employee = {
        uid: eid
        for uid, eid in db.query(User.id, User.employee_id)
        .filter(User.employee_id.in_(employee_ids))
        .all()
    }
    rows = (
        db.query(CashAdvanceRequest)
        .filter(
            CashAdvanceRequest.status == "approved",
            # Revised terms not accepted yet: no money out, nothing to deduct.
            or_(
                CashAdvanceRequest.revised_terms_status.is_(None),
                CashAdvanceRequest.revised_terms_status != "pending",
            ),
            or_(
                CashAdvanceRequest.employee_id.in_(employee_ids),
                CashAdvanceRequest.user_id.in_(list(user_employee) or [0]),
            ),
        )
        .order_by(CashAdvanceRequest.approved_at.asc(), CashAdvanceRequest.id.asc())
        .all()
    )
    _, end = _cutoff_bounds(cutoff_period)
    by_employee = defaultdict(list)
    for req in rows:
        emp = req.employee_id or user_employee.get(req.user_id)
        if emp in employee_ids and (cutoff_period is None or _in_cutoff(req, end)):
            by_employee[emp].append(req)
    for reqs in by_employee.values():
        reqs.sort(key=_payment_order)
    return by_employee


def _deducted(db: Session, request_ids: list[int], cutoff_period: str):
    """Per request: (deducted outside this cutoff, deducted in this
    cutoff, paid before this cutoff). The last is for the payslip's
    balance: earlier cutoffs, hand-recorded payments up to the cutoff's
    last day, and adjustments -- not later cutoffs."""
    other = defaultdict(Decimal)
    this = defaultdict(Decimal)
    before = defaultdict(Decimal)
    if not request_ids:
        return other, this, before
    start, end = _cutoff_bounds(cutoff_period)
    for log in db.query(CashAdvanceDeductionLog).filter(
        CashAdvanceDeductionLog.cash_advance_request_id.in_(request_ids)
    ):
        amount = _money(log.amount)
        rid = log.cash_advance_request_id
        if log.payroll_cutoff_period == cutoff_period:
            this[rid] += amount
            continue
        other[rid] += amount
        if log.payroll_cutoff_period:
            log_start, _ = _cutoff_bounds(log.payroll_cutoff_period)
            counts = start is None or log_start is None or log_start < start
        else:
            day = _ph_day(log.recorded_at)
            counts = (
                (log.entry_type or "deduction") == "adjustment"
                or end is None
                or day is None
                or day <= end
            )
        if counts:
            before[rid] += amount
    return other, this, before


def _payable(req: CashAdvanceRequest) -> Decimal:
    return _money(
        req.approved_amount if req.approved_amount is not None else req.amount
    )


def payroll_suggestions(
    db: Session, employee_ids: list[int], cutoff_period: str
) -> dict[int, dict]:
    """Per employee with an outstanding (or this-cutoff) cash advance:
    - suggested: sum of each advance's per-pay amount, capped at what's left
    - posted: what was already deducted for this cutoff (if generated before)
    - balance_before: total owed before this cutoff's deduction
    """
    by_employee = _approved_requests(db, employee_ids, cutoff_period)
    request_ids = [r.id for reqs in by_employee.values() for r in reqs]
    other, this, before = _deducted(db, request_ids, cutoff_period)

    result = {}
    for emp, reqs in by_employee.items():
        balance_before = Decimal("0")
        suggested = Decimal("0")
        posted = Decimal("0")
        for req in reqs:
            # What's really left (never deduct more than that)...
            remaining = max(_payable(req) - other[req.id], Decimal("0"))
            # ...and the balance as of this cutoff, for the payslip.
            balance_before += max(_payable(req) - before[req.id], Decimal("0"))
            suggested += min(_money(req.deduction_per_pay_amount), remaining)
            posted += this[req.id]
        if balance_before <= 0 and posted <= 0:
            continue
        result[emp] = {
            "suggested": float(suggested),
            "posted": float(posted) if posted > 0 else None,
            "balance_before": float(balance_before),
        }
    return result


def apply_payroll_deduction(
    db: Session,
    employee_id: int,
    cutoff_period: str,
    amount,
    user_id: int | None,
) -> dict:
    """Records `amount` as this cutoff's cash advance deduction for the
    employee, replacing anything recorded for the same cutoff before.
    Spread across their advances oldest first, never beyond what's owed.
    Does not commit. Returns the amount actually applied and the balance
    left afterwards."""
    # Clear this cutoff's entries on all their advances (one posted here
    # before the "as of cutoff" rule included), then deduct only from the
    # advances that belong to this cutoff.
    all_ids = [r.id for r in _approved_requests(db, [employee_id]).get(employee_id, [])]
    if all_ids:
        db.query(CashAdvanceDeductionLog).filter(
            CashAdvanceDeductionLog.cash_advance_request_id.in_(all_ids),
            CashAdvanceDeductionLog.payroll_cutoff_period == cutoff_period,
        ).delete(synchronize_session=False)

    reqs = _approved_requests(db, [employee_id], cutoff_period).get(employee_id, [])
    request_ids = [r.id for r in reqs]
    other, _, before = _deducted(db, request_ids, cutoff_period)
    to_apply = max(_money(amount), Decimal("0"))
    remaining = {
        req.id: max(_payable(req) - other[req.id], Decimal("0")) for req in reqs
    }
    take = defaultdict(Decimal)
    left = to_apply

    scheduled = sum(
        (min(_money(req.deduction_per_pay_amount), remaining[req.id]) for req in reqs),
        Decimal("0"),
    )
    if to_apply < scheduled:
        # Short of the schedule (pay too low, or HR entered less): the
        # whole amount goes to the opening balance / oldest advance first,
        # up to what it still owes, before the next one gets anything.
        for req in reqs:
            share = min(remaining[req.id], left)
            take[req.id] += share
            left -= share
    else:
        # Each advance's own per-pay amount (its agreed schedule)...
        for req in reqs:
            share = min(_money(req.deduction_per_pay_amount), remaining[req.id], left)
            take[req.id] += share
            left -= share
    # ...then anything extra goes to the oldest advance first.
    for req in reqs:
        extra = min(remaining[req.id] - take[req.id], left)
        take[req.id] += extra
        left -= extra

    for req in reqs:
        if take[req.id] > 0:
            db.add(
                CashAdvanceDeductionLog(
                    cash_advance_request_id=req.id,
                    amount=take[req.id],
                    note=f"Payroll deduction ({cutoff_period.replace('_', ' to ')})",
                    recorded_by_user_id=user_id,
                    payroll_cutoff_period=cutoff_period,
                )
            )

    applied = sum(take.values(), Decimal("0"))
    # As of this cutoff, like the payslip's balance before (payroll_suggestions).
    as_of = sum((max(_payable(r) - before[r.id], Decimal("0")) for r in reqs), Decimal("0"))
    balance_after = max(as_of - applied, Decimal("0"))
    return {"applied": float(applied), "balance_after": float(balance_after)}
