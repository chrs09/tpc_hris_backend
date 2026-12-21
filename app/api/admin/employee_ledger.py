# app/api/admin/employee_ledger.py
#
# Employee Transactions (superadmin): search a name (matched anywhere,
# like %ian%), pick the person, and see every pay / money record under
# them on one timeline -- pay rate and position changes, payslips,
# payroll adjustments, cash advances and their deductions, loans and
# payments, trip charges and deductions, trip budgets / expense reports,
# incentives, fuel, finance expenses naming them, and stock issued to them.
#
# Read only. Each row links to the page that owns the record.
#
# Row "flow": "in" = money to the employee, "out" = taken from their pay,
# "info" = a record with an amount that isn't money to / from them
# (a rate, a company expense, something not yet released). Totals count
# only rows marked "counted" (released / paid / deducted).

from datetime import date, datetime
from urllib.parse import quote

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import and_, or_
from sqlalchemy.orm import Session, load_only

from app.core.database import get_db
from app.core.dependencies import require_superadmin

router = APIRouter(prefix="/employee-ledger", tags=["Employee Transactions"])

TYPES = {
    "pay_rate": "Pay & position",
    "payslip": "Payslips",
    "adjustment": "Payroll adjustments",
    "cash_advance": "Cash advances",
    "loan": "Loans",
    "trip_charge": "Trip charges",
    "trip_expense": "Trip expenses",
    "incentive": "Incentives",
    "fuel": "Fuel",
    "expense": "Finance expenses",
    "stock": "Stock issued",
}


def _like(term: str) -> str:
    escaped = term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"%{escaped}%"


def _num(v):
    return float(v) if v is not None else None


def _day(v):
    """A date / datetime (UTC) as a PH calendar date string."""
    if v is None:
        return None
    if isinstance(v, datetime):
        from app.utils.timezone import utc_to_ph_date

        return utc_to_ph_date(v).isoformat()
    if isinstance(v, date):
        return v.isoformat()
    return str(v)[:10]


def _join(*parts) -> str:
    return " · ".join(str(p) for p in parts if p not in (None, ""))


def _peso(v) -> str:
    return "—" if v is None else f"₱{float(v):,.2f}"


def _cutoff_end(key):
    """Cutoff keys look like "2026-10-01_2026-10-15": the end date."""
    part = (key or "").split("_")[-1]
    return part if len(part) == 10 and part[4] == "-" else None


def _cutoff(key) -> str:
    """ "2026-10-01_2026-10-15" -> "Oct 1 – 15, 2026"; other keys as they are."""
    try:
        a, b = (date.fromisoformat(x) for x in (key or "").split("_"))
    except ValueError:
        return key or ""
    if a.year == b.year and a.month == b.month:
        return f"{a:%b} {a.day} – {b.day}, {b.year}"
    return f"{a:%b} {a.day} – {b:%b} {b.day}, {b.year}"


def _name(e) -> str:
    return " ".join(p for p in [e.first_name, e.middle_name, e.last_name, e.suffix] if p)


@router.get("/search")
def search_people(
    q: str = Query(..., min_length=1, max_length=100),
    db: Session = Depends(get_db),
    _user=Depends(require_superadmin),
):
    from app.models.employees import Employee

    term = q.strip()
    if len(term) < 2:
        raise HTTPException(status_code=400, detail="Type at least 2 characters.")
    like = _like(term)
    full = Employee.first_name + " " + Employee.last_name
    rows = (
        db.query(Employee)
        .options(load_only(
            Employee.id, Employee.first_name, Employee.middle_name, Employee.last_name,
            Employee.suffix, Employee.position, Employee.department, Employee.is_active,
        ))
        .filter(or_(
            Employee.first_name.ilike(like, escape="\\"),
            Employee.last_name.ilike(like, escape="\\"),
            Employee.middle_name.ilike(like, escape="\\"),
            full.ilike(like, escape="\\"),
        ))
        .order_by(Employee.is_active.desc(), Employee.last_name, Employee.first_name)
        .limit(50)
        .all()
    )
    return [
        {
            "id": e.id,
            "name": _name(e),
            "position": e.position,
            "department": e.department,
            "is_active": bool(e.is_active),
        }
        for e in rows
    ]


@router.get("/{employee_id}")
def employee_ledger(
    employee_id: int,
    date_from: date | None = None,
    date_to: date | None = None,
    db: Session = Depends(get_db),
    _user=Depends(require_superadmin),
):
    from app.models.employee_bank import EmployeeBank
    from app.models.employees import Employee
    from app.models.user import User

    emp = db.get(Employee, employee_id)
    if emp is None:
        raise HTTPException(status_code=404, detail="Employee not found.")
    bank = db.query(EmployeeBank).filter_by(employee_id=emp.id).first()
    user_ids = [uid for (uid,) in db.query(User.id).filter(User.employee_id == emp.id)]
    last_q = quote(emp.last_name or "")

    items: list[dict] = []
    skipped: list[str] = []

    def add(type_, ref, day, title, detail=None, amount=None, flow="info",
            status=None, path=None, counted=False):
        items.append({
            "key": f"{type_}-{ref}",
            "type": type_,
            "date": day,
            "title": title,
            "detail": detail or None,
            "amount": amount,
            "flow": flow,
            "status": status,
            "path": path,
            "counted": bool(counted) and amount is not None and flow in ("in", "out"),
        })

    # One source failing (e.g. a table not migrated yet) doesn't hide the rest.
    def source(type_, fn):
        try:
            fn()
        except Exception as exc:  # noqa: BLE001
            db.rollback()
            skipped.append(f"{TYPES[type_]}: {exc.__class__.__name__}")

    # ---- Pay rate / position changes (Work History) ----
    def pay_rates():
        from app.models.employee_job_change import EmployeeJobChange as J

        rows = (
            db.query(J).filter(J.employee_id == emp.id)
            .order_by(J.effective_date, J.id).all()
        )
        prev = None
        fields = [
            ("daily_rate", "Daily rate", True),
            ("monthly_basic", "Monthly basic", True),
            ("monthly_allow", "Allowance", True),
            ("position", "Position", False),
            ("department", "Department", False),
            ("payroll_type", "Payroll type", False),
            ("employment_type", "Employment", False),
        ]
        for r in rows:
            status = (r.status or "").upper()
            changes, ups, downs, main_delta = [], 0, 0, None
            for attr, label, is_money in fields:
                new = getattr(r, attr)
                old = getattr(prev, attr) if prev is not None else None
                if new is None or (prev is not None and old == new):
                    continue
                if is_money:
                    if old is not None:
                        delta = float(new) - float(old)
                        ups += delta > 0
                        downs += delta < 0
                        if main_delta is None and attr in ("daily_rate", "monthly_basic"):
                            main_delta = round(delta, 2)
                        changes.append(f"{label} {_peso(old)} → {_peso(new)}")
                    else:
                        changes.append(f"{label} {_peso(new)}")
                elif prev is not None:
                    changes.append(f"{label} {old or '—'} → {new}")
                else:
                    changes.append(f"{label} {new}")
            if (r.kind or "").upper() == "HIRED":
                title = "Hired"
            elif ups and not downs:
                title = "Pay increase"
            elif downs and not ups:
                title = "Pay decrease"
            elif ups or downs:
                title = "Pay change"
            else:
                title = "Job change"
            add(
                "pay_rate", r.id, _day(r.effective_date), title,
                _join("; ".join(changes), r.reason),
                amount=main_delta, flow="info", status=status.lower() or None,
                path=f"/dashboard/employees?q={last_q}",
            )
            # Only changes that took effect are the base for the next one.
            if status in ("APPLIED", "SCHEDULED"):
                prev = r

    # ---- Payslips (released) + saved payroll not released yet ----
    def payslips():
        from app.models.payroll_deductions import PayrollDeduction as D
        from app.models.payslip_release import PayslipRelease as P

        released = set()
        for p in (
            db.query(P).options(load_only(
                P.id, P.cutoff_period, P.segment, P.period_start, P.period_end,
                P.payout_date, P.gross_pay, P.net_pay, P.department,
            ))
            .filter(P.employee_id == emp.id).all()
        ):
            released.add((p.cutoff_period, p.segment or ""))
            add(
                "payslip", p.id, _day(p.period_end),
                f"Payslip {_cutoff(p.cutoff_period)}" + (f" ({p.segment})" if p.segment else ""),
                _join(f"Gross {_peso(p.gross_pay)}", f"Payout {p.payout_date}" if p.payout_date else None),
                amount=_num(p.net_pay), flow="in", status="released",
                path="/dashboard/payroll-locked", counted=True,
            )
        for d in db.query(D).filter(D.employee_id == emp.id).all():
            if (d.cutoff_period, d.segment or "") in released:
                continue
            ded = [
                ("SSS", d.sss_deduction), ("PhilHealth", d.philhealth_deduction),
                ("Pag-IBIG", d.pagibig_deduction), ("Tax", d.withholding_tax),
                ("CA", d.cash_advance_deduction), ("Trip charges", d.trip_charge_deduction),
                ("Other", d.other_deduction),
            ]
            add(
                "payslip", f"d{d.id}", _cutoff_end(d.cutoff_period) or _day(d.updated_at or d.created_at),
                f"Payroll {_cutoff(d.cutoff_period)}" + (f" ({d.segment})" if d.segment else ""),
                _join(
                    f"Gross {_peso(d.gross_pay)}",
                    ", ".join(f"{k} {_peso(v)}" for k, v in ded if v),
                ),
                amount=_num(d.net_pay), flow="info", status="not released",
                path="/dashboard/payroll",
            )

    # ---- Payroll adjustment runs ----
    def adjustments():
        from app.models.payroll_adjustment import PayrollAdjustmentLine as L
        from app.models.payroll_adjustment import PayrollAdjustmentRun as R

        for line, run in (
            db.query(L, R).join(R, R.id == L.run_id).filter(L.employee_id == emp.id).all()
        ):
            st = (run.status or "").upper()
            if st == "CANCELLED":
                continue
            deduct = (line.kind or "").upper() == "DEDUCT"
            add(
                "adjustment", line.id, _day(run.pay_date or run.created_at),
                f"{'Deduction' if deduct else 'Addition'}: {line.description}",
                _join(f"Adjustment #{run.number} for {_cutoff(run.cutoff_period)}", run.note),
                amount=_num(line.amount), flow="out" if deduct else "in",
                status=st.lower(), path="/dashboard/payroll-locked", counted=st == "PAID",
            )

    # ---- Cash advances + deductions ----
    def cash_advances():
        from app.models.cash_advance_deduction_log import CashAdvanceDeductionLog as Log
        from app.models.cash_advance_request import CashAdvanceRequest as CA

        who = [CA.employee_id == emp.id]
        if user_ids:
            who.append(and_(CA.employee_id.is_(None), CA.user_id.in_(user_ids)))
        cas = db.query(CA).filter(or_(*who)).all()
        for ca in cas:
            amt = ca.approved_amount if ca.approved_amount is not None else ca.amount
            ref = ca.reference_no or f"#{ca.id}"
            add(
                "cash_advance", ca.id, _day(ca.released_at or ca.approved_at or ca.created_at),
                f"Cash advance {ref}",
                _join(ca.reason, f"{_peso(ca.deduction_per_pay_amount)} per pay",
                      "archived" if ca.is_archived else None),
                amount=_num(amt), flow="in" if ca.released_at else "info",
                status=ca.status, path="/dashboard/approvals?tab=cash_advance",
                counted=ca.released_at is not None,
            )
        ids = [ca.id for ca in cas]
        refs = {ca.id: ca.reference_no or f"#{ca.id}" for ca in cas}
        if ids:
            for log in db.query(Log).filter(Log.cash_advance_request_id.in_(ids)).all():
                is_adj = (log.entry_type or "deduction") == "adjustment"
                add(
                    "cash_advance", f"l{log.id}", _cutoff_end(log.payroll_cutoff_period) or _day(log.recorded_at),
                    f"{'Balance adjustment' if is_adj else 'CA deduction'} ({refs[log.cash_advance_request_id]})",
                    _join(_cutoff(log.payroll_cutoff_period), log.note),
                    amount=_num(log.amount), flow="info" if is_adj else "out",
                    status="adjustment" if is_adj else "deducted",
                    path="/dashboard/approvals?tab=cash_advance", counted=not is_adj,
                )

    # ---- SSS / Pag-IBIG loans + payments ----
    def loans():
        from app.models.employee_loan import EmployeeLoan as Loan
        from app.models.employee_loan import EmployeeLoanPayment as Pay

        loans_ = db.query(Loan).filter(Loan.employee_id == emp.id).all()
        for ln in loans_:
            add(
                "loan", ln.id, _day(ln.start_date),
                f"{ln.loan_type} loan" + (f" {ln.reference_no}" if ln.reference_no else ""),
                _join(f"{_peso(ln.monthly_amortization)} a month × {ln.terms_months}", ln.notes),
                amount=_num(ln.loan_amount), flow="info", status=(ln.status or "").lower(),
                path=f"/dashboard/finance/loans?q={last_q}",
            )
        kinds = {ln.id: ln.loan_type for ln in loans_}
        if kinds:
            for p in db.query(Pay).filter(Pay.loan_id.in_(list(kinds))).all():
                add(
                    "loan", f"p{p.id}", _cutoff_end(p.cutoff_period) or _day(p.created_at),
                    f"{kinds[p.loan_id]} loan payment",
                    _join(_cutoff(p.cutoff_period), p.note),
                    amount=_num(p.amount), flow="out", status="deducted",
                    path=f"/dashboard/finance/loans?q={last_q}", counted=True,
                )

    # ---- Trip charges (their share) + deductions ----
    def trip_charges():
        from app.models.trip_charge import TripCharge as C
        from app.models.trip_charge import TripChargeAllocation as A
        from app.models.trip_charge import TripChargeDeductionLog as Log

        allocs = (
            db.query(A, C).join(C, C.id == A.trip_charge_id).filter(A.employee_id == emp.id).all()
        )
        labels = {}
        for a, c in allocs:
            label = _join((c.charge_type or "").replace("_", " ").title(), c.shipment_no)
            labels[a.id] = label
            add(
                "trip_charge", a.id, _day(c.incident_date),
                f"Trip charge: {label}",
                _join(c.item, c.description, f"{_peso(a.deduction_per_pay)} per pay" if a.deduction_per_pay else None),
                amount=_num(a.amount), flow="info", status=c.status,
                path="/dashboard/admin/trip-charges",
            )
        if labels:
            for log in db.query(Log).filter(Log.allocation_id.in_(list(labels))).all():
                add(
                    "trip_charge", f"l{log.id}", _cutoff_end(log.payroll_cutoff_period) or _day(log.recorded_at),
                    f"Trip charge deduction ({labels[log.allocation_id]})",
                    _cutoff(log.payroll_cutoff_period),
                    amount=_num(log.amount), flow="out", status="deducted",
                    path="/dashboard/admin/trip-charges", counted=True,
                )

    # ---- Trip budgets / expense reports ----
    def trip_expenses():
        from app.models.trip_expense import TripExpense as X

        for x in db.query(X).filter(X.employee_id == emp.id).all():
            budget = (x.kind or "") == "budget"
            if budget:
                amt = x.released_amount if x.released_amount is not None else x.budget_total
                add(
                    "trip_expense", x.id, _day(x.released_at or x.submitted_at or x.created_at),
                    "Trip budget",
                    _join(x.purpose, f"Short {_peso(x.short_amount)} ({x.short_settlement})" if x.short_amount else None),
                    amount=_num(amt), flow="in" if x.released_at else "info", status=x.status,
                    path="/dashboard/approvals?tab=trip_expense", counted=x.released_at is not None,
                )
            else:
                paid = x.reimburse_amount is not None and x.reimburse_payroll_date is not None
                add(
                    "trip_expense", x.id, _day(x.reimburse_payroll_date or x.submitted_at or x.created_at),
                    "Expense report (reimbursement)",
                    _join(x.purpose, f"With payroll {x.reimburse_payroll_date}" if x.reimburse_payroll_date else None),
                    amount=_num(x.reimburse_amount if x.reimburse_amount is not None else x.allowed_total),
                    flow="in" if paid else "info", status=x.status,
                    path="/dashboard/approvals?tab=trip_expense", counted=paid,
                )

    # ---- Incentives (runs + reports) ----
    def incentives():
        from app.models.incentive_report import IncentiveReport as Rep
        from app.models.incentive_report import IncentiveReportLine as RepLine
        from app.models.incentive_run import IncentiveRun as Run
        from app.models.incentive_run import IncentiveRunLine as RunLine

        for line, run in (
            db.query(RunLine, Run).join(Run, Run.id == RunLine.run_id)
            .filter(RunLine.employee_id == emp.id).all()
        ):
            st = (run.status or "").upper()
            if st == "CANCELLED":
                continue
            add(
                "incentive", f"r{line.id}", _day(run.released_on or run.payroll_date or run.period_end),
                f"Incentive: {line.program_name}" + (" (adjustment)" if line.is_adjustment else ""),
                _join(run.name, f"{run.period_start} – {run.period_end}", line.note),
                amount=_num(line.amount), flow="in" if st == "RELEASED" else "info",
                status=st.lower(), path="/dashboard/incentive-runs", counted=st == "RELEASED",
            )
        for line, rep in (
            db.query(RepLine, Rep).join(Rep, Rep.id == RepLine.report_id)
            .filter(RepLine.employee_id == emp.id).all()
        ):
            st = (rep.status or "").upper()
            rejected = (line.status or "") == "rejected"
            paid = st == "RELEASED" and not rejected
            add(
                "incentive", f"p{line.id}", _day(line.day or rep.release_date),
                f"Incentive: {rep.program_name}",
                _join(rep.memo_no, f"{rep.period_start} – {rep.period_end}", line.reason),
                amount=_num(line.amount), flow="in" if paid else "info",
                status="rejected" if rejected else st.lower(),
                path="/dashboard/incentive-reports", counted=paid,
            )

    # ---- Fuel (company cost, for reference) ----
    def fuel():
        from app.models.fuel_request import FuelRequest as F

        who = [F.employee_id == emp.id]
        if user_ids:
            who.append(and_(F.employee_id.is_(None), F.user_id.in_(user_ids)))
        for f in db.query(F).filter(or_(*who)).all():
            liters = f.actual_liters if f.actual_liters is not None else f.liters
            add(
                "fuel", f.id, _day(f.completed_at or f.issued_at or f.created_at),
                f"Fuel {f.plate_number}",
                _join(f"{float(liters):,.2f} L" if liters is not None else None, f.city, f.note),
                amount=_num(f.actual_price), flow="info", status=f.status,
                path="/dashboard/admin/fuel-consumption",
            )

    # ---- Finance expenses naming them (free text) ----
    def expenses():
        from app.models.finance_expense import FinanceExpense as E

        first, last = (emp.first_name or "").strip(), (emp.last_name or "").strip()
        if not first or not last:
            return
        cols = [E.responsible, E.requested_by, E.received_by]
        cond = or_(*[
            and_(c.ilike(_like(first), escape="\\"), c.ilike(_like(last), escape="\\"))
            for c in cols
        ])
        for e in db.query(E).filter(cond).all():
            role = next(
                (lbl for lbl, v in (("Responsible", e.responsible), ("Requested by", e.requested_by),
                                    ("Received by", e.received_by))
                 if v and first.lower() in v.lower() and last.lower() in v.lower()),
                None,
            )
            add(
                "expense", e.id, _day(e.date or e.encoded_date or e.created_at),
                f"Expense {e.expense_number or '#' + str(e.id)}",
                _join(role, e.particulars, e.supplier, e.category),
                amount=_num(e.amount), flow="info", status=e.status,
                path=f"/dashboard/finance/expenses?q={quote(e.expense_number or '')}",
            )

    # ---- Stock issued to them ----
    def stock():
        from app.models.expense_setup import StockIssuance as S

        for s in db.query(S).filter(S.received_by_employee_id == emp.id).all():
            cost = float(s.qty) * float(s.unit_cost) if s.unit_cost is not None else None
            add(
                "stock", s.id, _day(s.issued_on),
                f"Stock: {s.particular.name if s.particular else 'item'} × {float(s.qty):g}",
                _join(s.reason, s.work_order_no, s.notes),
                amount=round(cost, 2) if cost is not None else None, flow="info",
                status="voided" if s.voided_at else "issued",
                path="/dashboard/finance/stock-issuance",
            )

    for type_, fn in [
        ("pay_rate", pay_rates), ("payslip", payslips), ("adjustment", adjustments),
        ("cash_advance", cash_advances), ("loan", loans), ("trip_charge", trip_charges),
        ("trip_expense", trip_expenses), ("incentive", incentives), ("fuel", fuel),
        ("expense", expenses), ("stock", stock),
    ]:
        source(type_, fn)

    lo = date_from.isoformat() if date_from else None
    hi = date_to.isoformat() if date_to else None
    if lo or hi:
        items = [
            i for i in items
            if i["date"] and (not lo or i["date"] >= lo) and (not hi or i["date"] <= hi)
        ]
    items.sort(key=lambda i: (i["date"] or "", i["key"]), reverse=True)

    totals = {}
    for i in items:
        t = totals.setdefault(i["type"], {"type": i["type"], "label": TYPES[i["type"]],
                                          "count": 0, "in": 0.0, "out": 0.0})
        t["count"] += 1
        if i["counted"]:
            t[i["flow"]] += i["amount"]
    for t in totals.values():
        t["in"], t["out"] = round(t["in"], 2), round(t["out"], 2)

    return {
        "employee": {
            "id": emp.id,
            "name": _name(emp),
            "position": emp.position,
            "department": emp.department,
            "is_active": bool(emp.is_active),
            "date_hired": _day(emp.date_hired),
            "daily_rate": _num(emp.daily_rate),
            "monthly_basic": _num(emp.monthly_basic),
            "monthly_allow": _num(emp.monthly_allow),
            "payroll_type": emp.payroll_type,
            "bank_type": bank.bank_type if bank else None,
        },
        "types": [{"type": k, "label": v} for k, v in TYPES.items()],
        "totals": [totals[k] for k in TYPES if k in totals],
        "items": items,
        "skipped": skipped,
    }
