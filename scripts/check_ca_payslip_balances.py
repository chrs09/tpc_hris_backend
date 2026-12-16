"""
Read-only check: payslips whose cash advance balance lines are off.

Before Dec 16, 2026 a payslip's "Cash Advance Current" / "Cash Advance
Balance" were the balance on the day the pay run was generated (often
payday), so changes after the cutoff -- an advance released after the
cutoff end, an adjustment, a later cutoff's deduction -- leaked into it.
They're now worked out as of the cutoff (app/services/cash_advance_payroll.py).

This goes through every pay run's snapshot and lists each employee whose
payslip shows a different "before this pay" / "left after this pay" from
the as-of-cutoff figures. Changes nothing.

    python -m scripts.check_ca_payslip_balances
    python -m scripts.check_ca_payslip_balances --since 2026-11-01

What to do with the list:
- Run not approved yet (GENERATED / FOR_REVIEW / CONTRIBUTIONS /
  HEAD_REVIEW): return it and regenerate.
- APPROVED / LOCKED / PAID: frozen. Only the two balance lines are off;
  the amount deducted and the net pay are what was actually posted.
- "deducted" differs from "posted": the payslip's cash advance isn't
  what the ledger has for that cutoff -- look at that one by hand.
"""

import argparse
import json
from datetime import date

import app.models  # noqa: F401  (register every model before querying)
from app.core.database import SessionLocal
from app.models.cash_advance_deduction_log import CashAdvanceDeductionLog
from app.models.payroll_run import PayrollRun
from app.services.cash_advance_payroll import _approved_requests, _deducted, _money, _payable


def as_of_before(db, employee_id: int, cutoff_period: str) -> float:
    """Owed before this cutoff's deduction, as of the cutoff."""
    reqs = _approved_requests(db, [employee_id], cutoff_period).get(employee_id, [])
    _, _, before = _deducted(db, [r.id for r in reqs], cutoff_period)
    return float(sum((max(_payable(r) - before[r.id], 0) for r in reqs), _money(0)))


def posted(db, employee_id: int, cutoff_period: str) -> float:
    """What the ledger has as this cutoff's deduction (all their advances)."""
    reqs = _approved_requests(db, [employee_id]).get(employee_id, [])
    ids = [r.id for r in reqs] or [0]
    total = sum(
        float(log.amount)
        for log in db.query(CashAdvanceDeductionLog).filter(
            CashAdvanceDeductionLog.cash_advance_request_id.in_(ids),
            CashAdvanceDeductionLog.payroll_cutoff_period == cutoff_period,
        )
    )
    return round(total, 2)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--since", help="only cutoffs starting on/after YYYY-MM-DD")
    args = parser.parse_args()
    since = date.fromisoformat(args.since) if args.since else None

    db = SessionLocal()
    try:
        runs = db.query(PayrollRun).filter(PayrollRun.snapshot.isnot(None))
        if since:
            runs = runs.filter(PayrollRun.period_start >= since)
        runs = runs.order_by(PayrollRun.period_start, PayrollRun.department).all()

        found = 0
        checked = 0
        for run in runs:
            try:
                rows = json.loads(run.snapshot).get("rows") or []
            except (ValueError, TypeError):
                continue
            for row in rows:
                shown_before = row.get("cashAdvanceBalanceBefore")
                if shown_before is None:
                    continue
                emp = row.get("employee") or {}
                if not emp.get("id"):
                    continue
                checked += 1
                amount = round(float(row.get("cashAdvance") or 0), 2)
                shown_after = row.get("cashAdvanceBalanceAfter")
                right_before = round(as_of_before(db, emp["id"], run.cutoff_period), 2)
                right_after = round(max(right_before - amount, 0), 2)
                ledger = posted(db, emp["id"], run.cutoff_period)
                off = (
                    abs(float(shown_before) - right_before) >= 0.01
                    or shown_after is None
                    or abs(float(shown_after) - right_after) >= 0.01
                    or abs(ledger - amount) >= 0.01
                )
                if not off:
                    continue
                found += 1
                name = f"{emp.get('first_name', '')} {emp.get('last_name', '')}".strip()
                print(
                    f"{run.cutoff_period}  {run.department:<28} {run.status:<13} "
                    f"{name:<28} shown {float(shown_before):>10,.2f} -> "
                    f"{float(shown_after or 0):>10,.2f}   correct {right_before:>10,.2f} -> "
                    f"{right_after:>10,.2f}   deducted {amount:,.2f}"
                    + (f"  (ledger has {ledger:,.2f})" if abs(ledger - amount) >= 0.01 else "")
                )
        print(f"\n{found} payslip(s) off, out of {checked} with a cash advance balance.")
    finally:
        db.close()


if __name__ == "__main__":
    main()
