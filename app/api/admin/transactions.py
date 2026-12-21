# app/api/admin/transactions.py
#
# Administrator -> Transactions (superadmin). One search box across the
# modules, results grouped the way the sidebar is (HRIS, Trip Management,
# Customers, Suppliers, Fleet Management, Cash Advance, Finance, Tickets).
# Pick a result to see everything recorded under it on one timeline:
#
#   employee      every pay / money record + trips, leave, overtime, time
#                 corrections, schedule changes, incidents
#                 (app/api/admin/employee_ledger.py)
#   vehicle       trips, fuel, maintenance, fleet status, OR renewals, ...
#                 (app/api/admin/employee_ledger.py)
#   trip          dispatch / start / end, review, corrections, special
#                 rate, fuel, budgets, charges, incidents, blocked shipments
#   customer      its trips (and its branches')
#   supplier      finance expenses from it
#   cash_advance  filed, approved, released, deductions, corrections
#   expense       encoded, countered, received, returned, paid, its lines,
#                 line changes
#   ticket        opened, comments
#
# Read only. Every timeline has the same shape: header, types, totals,
# items (see employee_ledger._collector), skipped, notes; "money" says
# which totals columns apply ("inout", "cost" or "none").

import json
from datetime import date, datetime, time, timedelta
from urllib.parse import quote

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import func, or_
from sqlalchemy.orm import Session, load_only

from app.api.admin.employee_ledger import (
    _collector, _cutoff, _cutoff_end, _day, _finish, _join, _like, _num, _peso,
    employee_ledger, search_people, vehicle_ledger,
)
from app.core.database import get_db
from app.core.dependencies import require_superadmin

router = APIRouter(prefix="/transactions", tags=["Transactions"])

PER_GROUP = 15
# Customers can have thousands of trips: newest first, capped.
CUSTOMER_TRIP_CAP = 1000

KINDS = ["employee", "trip", "customer", "supplier", "vehicle", "cash_advance", "expense", "ticket"]


def _status(v):
    return str(getattr(v, "value", v) or "").lower() or None


def _user_names(db, ids):
    from app.models.employees import Employee
    from app.models.user import User

    ids = {i for i in ids if i}
    if not ids:
        return {}
    rows = (
        db.query(User.id, Employee.first_name, Employee.last_name, User.username)
        .outerjoin(Employee, Employee.id == User.employee_id)
        .filter(User.id.in_(ids)).all()
    )
    return {uid: (f"{f or ''} {l or ''}".strip() or un) for uid, f, l, un in rows}


def _emp_names(db, ids):
    from app.models.employees import Employee

    ids = {i for i in ids if i}
    if not ids:
        return {}
    rows = db.query(Employee.id, Employee.first_name, Employee.last_name).filter(Employee.id.in_(ids)).all()
    return {i: f"{f or ''} {l or ''}".strip() for i, f, l in rows}


def _source(db, labels, skipped):
    def run(type_, fn):
        try:
            fn()
        except Exception as exc:  # noqa: BLE001
            db.rollback()
            skipped.append(f"{labels[type_]}: {exc.__class__.__name__}")
    return run


def _result(kind, header, labels, money, items, skipped, date_from, date_to, notes=None):
    items, totals = _finish(items, labels, date_from, date_to)
    return {
        "kind": kind,
        "header": header,
        "money": money,
        "types": [{"type": k, "label": v} for k, v in labels.items()],
        "totals": totals,
        "items": items,
        "skipped": skipped,
        "notes": notes or [],
    }


# ---------------------------------------------------------------- search

@router.get("/search")
def search(
    q: str = Query(..., min_length=1, max_length=100),
    db: Session = Depends(get_db),
    _user=Depends(require_superadmin),
):
    from app.models.cash_advance_request import CashAdvanceRequest as CA
    from app.models.customer import Customer
    from app.models.finance_expense import FinanceExpense as E
    from app.models.supplier import Supplier
    from app.models.ticket import Ticket
    from app.models.trips import Trip
    from app.models.vehicle_unit import VehicleUnit

    term = q.strip()
    if len(term) < 2:
        raise HTTPException(status_code=400, detail="Type at least 2 characters.")
    like = _like(term)

    def ilike(col):
        return col.ilike(like, escape="\\")

    groups = []

    def group(module, kind, label, rows):
        if rows:
            groups.append({"module": module, "kind": kind, "label": label, "rows": rows})

    # Employees + vehicles reuse the ledger search (name / plate rules).
    found = search_people(q=term, db=db, _user=None)

    def row(kind, id_, name, subtitle=None, active=True):
        return {"kind": kind, "id": id_, "name": name, "subtitle": subtitle or "", "is_active": active}

    group("HRIS", "employee", "Employees", [
        row("employee", r["id"], r["name"], _join(r["position"], r["department"]), r["is_active"])
        for r in found if r["kind"] == "employee"
    ][:50])

    trips = (
        db.query(Trip, VehicleUnit.plate_number)
        .outerjoin(VehicleUnit, VehicleUnit.id == Trip.vehicle_unit_id)
        .options(load_only(Trip.id, Trip.ticket_no, Trip.trip_code, Trip.shipment_numbers,
                           Trip.start_time, Trip.created_at, Trip.status, Trip.driver_id))
        .filter(or_(ilike(Trip.ticket_no), ilike(Trip.trip_code), ilike(Trip.shipment_numbers)))
        .order_by(Trip.id.desc()).limit(PER_GROUP).all()
    )
    names = _user_names(db, [t.driver_id for t, _ in trips])
    group("Trip Management", "trip", "Trips", [
        row("trip", t.id, f"Trip {t.ticket_no or t.trip_code or '#' + str(t.id)}",
            _join(_day(t.start_time or t.created_at), plate, names.get(t.driver_id),
                  f"Shipment {t.shipment_numbers}" if t.shipment_numbers else None))
        for t, plate in trips
    ])

    customers = (
        db.query(Customer).filter(or_(ilike(Customer.name), ilike(Customer.code)))
        .order_by(Customer.is_active.desc(), Customer.name).limit(PER_GROUP).all()
    )
    group("Customers", "customer", "Customers", [
        row("customer", c.id, c.name, _join(c.code, c.contact_person), bool(c.is_active)) for c in customers
    ])

    suppliers = (
        db.query(Supplier).filter(or_(ilike(Supplier.name), ilike(Supplier.tin), ilike(Supplier.contact_person)))
        .order_by(Supplier.is_active.desc(), Supplier.name).limit(PER_GROUP).all()
    )
    group("Suppliers", "supplier", "Suppliers", [
        row("supplier", s.id, s.name, _join(s.category, s.contact_person), bool(s.is_active)) for s in suppliers
    ])

    group("Fleet Management", "vehicle", "Vehicles", [
        row("vehicle", r["id"], r["name"], _join(r["position"], r["department"]), r["is_active"])
        for r in found if r["kind"] == "vehicle"
    ][:PER_GROUP])

    cas = (
        db.query(CA).filter(ilike(CA.reference_no)).order_by(CA.id.desc()).limit(PER_GROUP).all()
    )
    ca_emp = _emp_names(db, [c.employee_id for c in cas])
    ca_usr = _user_names(db, [c.user_id for c in cas if not c.employee_id])
    group("Cash Advance", "cash_advance", "Cash advances", [
        row("cash_advance", c.id, f"Cash advance {c.reference_no}",
            _join(ca_emp.get(c.employee_id) or ca_usr.get(c.user_id),
                  _peso(c.approved_amount if c.approved_amount is not None else c.amount), c.status))
        for c in cas
    ])

    exps = (
        db.query(E).filter(or_(ilike(E.expense_number), ilike(E.receipt_number), ilike(E.po_number),
                               ilike(E.counter_number), ilike(E.check_number)))
        .order_by(E.id.desc()).limit(PER_GROUP).all()
    )
    group("Finance", "expense", "Expenses", [
        row("expense", e.id, f"Expense {e.expense_number or '#' + str(e.id)}",
            _join(e.supplier, _peso(e.amount), e.status))
        for e in exps
    ])

    tickets = (
        db.query(Ticket).filter(or_(ilike(Ticket.ticket_no), ilike(Ticket.title)))
        .order_by(Ticket.id.desc()).limit(PER_GROUP).all()
    )
    group("Tickets", "ticket", "Tickets", [
        row("ticket", t.id, _join(t.ticket_no, t.title), _join(t.status, t.priority)) for t in tickets
    ])
    return groups


# ------------------------------------------------------------- timelines

def _employee(db, id_, date_from, date_to):
    res = employee_ledger(employee_id=id_, date_from=date_from, date_to=date_to, db=db, _user=None)
    e = res["employee"]
    facts = []
    if e["daily_rate"] is not None:
        facts.append({"label": "Daily rate", "value": _peso(e["daily_rate"])})
    if e["monthly_basic"] is not None:
        facts.append({"label": "Monthly basic", "value": _peso(e["monthly_basic"])})
    facts.append({"label": "Allowance", "value": _peso(e["monthly_allow"]) if e["monthly_allow"] is not None else "—"})
    facts.append({"label": "Bank", "value": e["bank_type"] or "—"})
    hired = date.fromisoformat(e["date_hired"]) if e["date_hired"] else None
    res["header"] = {
        "title": e["name"],
        "subtitle": _join(e["position"], e["department"], None if e["is_active"] else "inactive",
                          f"hired {hired:%b} {hired.day}, {hired.year}" if hired else None),
        "status": None,
        "facts": facts,
    }
    res["money"] = "inout"
    res.setdefault("notes", [])
    return res


def _vehicle(db, id_, date_from, date_to):
    res = vehicle_ledger(vehicle_id=id_, date_from=date_from, date_to=date_to, db=db, _user=None)
    v = res["vehicle"]
    res["header"] = {
        "title": v["plate_number"],
        "subtitle": _join(v["unit_code"], v["truck_type"], v["description"], None if v["is_active"] else "inactive"),
        "status": v["fleet_status"],
        "facts": [
            {"label": "Assigned driver", "value": v["assigned_driver"] or "—"},
            {"label": "OR expires", "value": v["or_expiration_date"] or "—"},
            {"label": "CR expires", "value": v["cr_expiration_date"] or "—"},
        ],
    }
    res["money"] = "cost"
    res.setdefault("notes", [])
    return res


TRIP_TYPES = {
    "trip": "Trip",
    "review": "Office / finance review",
    "correction": "Corrections",
    "rate": "Special rate",
    "fuel": "Fuel",
    "trip_expense": "Trip budgets",
    "trip_charge": "Trip charges",
    "incident": "Incidents",
    "blocked": "Blocked shipments",
}


def _trip(db, id_, date_from, date_to):
    from app.models.customer import Customer
    from app.models.trips import Trip
    from app.models.vehicle_unit import VehicleUnit

    t = db.get(Trip, id_)
    if t is None:
        raise HTTPException(status_code=404, detail="Trip not found.")
    items, add = _collector()
    skipped: list[str] = []
    run = _source(db, TRIP_TYPES, skipped)
    plate = db.query(VehicleUnit.plate_number).filter(VehicleUnit.id == t.vehicle_unit_id).scalar() if t.vehicle_unit_id else None
    customer = db.query(Customer.name).filter(Customer.id == t.customer_id).scalar() if t.customer_id else None
    names = _user_names(db, [t.driver_id, t.dispatched_by_user_id, t.special_rate_by_user_id])
    helpers = []
    try:
        from app.models.trip_helper import TripHelper

        hids = [h for (h,) in db.query(TripHelper.helper_id).filter(TripHelper.trip_id == t.id)]
        helpers = list(_emp_names(db, hids).values())
    except Exception:  # noqa: BLE001
        db.rollback()
    ref = t.ticket_no or t.trip_code or f"#{t.id}"
    shipments = [s.strip() for s in (t.shipment_numbers or "").split(",") if s.strip()]

    def life():
        add("trip", "d", _day(t.created_at), "Dispatched",
            _join(f"by {names.get(t.dispatched_by_user_id)}" if t.dispatched_by_user_id else None,
                  plate, t.unit_reason), status=None, path="/dashboard/admin/trips")
        if t.start_time:
            add("trip", "s", _day(t.start_time), "Started",
                _join(f"ODO {t.odometer_reading:,}" if t.odometer_reading else None), path="/dashboard/admin/trips")
        if t.end_time:
            add("trip", "e", _day(t.end_time), "Ended", None, status=_status(t.status), path="/dashboard/admin/trips")
        if t.is_archived:
            add("trip", "a", _day(t.archived_at), "Archived", None, status="archived")

    def review():
        from app.models.trip_finance_review import TripFinanceReview as R

        r = db.query(R).filter(R.trip_id == t.id).first()
        if r is None:
            return
        st = _status(r.status)
        add("review", r.id, _day(r.approved_at or r.office_reviewed_at or r.submitted_at),
            f"Review: {(st or '').replace('_', ' ')}",
            _join(r.coordinator_remarks, r.office_remarks, r.return_reason, r.block_reason, r.resolved_note),
            status=st, path="/dashboard/office/trips")

    def corrections():
        from app.models.trip_correction import TripCorrection as C

        for c in db.query(C).filter(C.trip_id == t.id).all():
            add("correction", c.id, _day(c.requested_at), "Trip correction",
                _join(c.reason, c.decision_note), status=c.status, path="/dashboard/admin/trip-corrections")

    def rate():
        if t.special_rate_at or t.special_driver_rate is not None or t.special_helper_rate is not None:
            add("rate", t.id, _day(t.special_rate_at or t.created_at), "Special rate set",
                _join(f"Driver {_peso(t.special_driver_rate)}" if t.special_driver_rate is not None else None,
                      f"Helper {_peso(t.special_helper_rate)}" if t.special_helper_rate is not None else None,
                      t.special_rate_note,
                      f"by {names.get(t.special_rate_by_user_id)}" if t.special_rate_by_user_id else None))

    def fuel():
        from app.models.fuel_request import FuelRequest as F

        rows = db.query(F).filter(F.trip_id == t.id).all()
        who = _user_names(db, [f.user_id for f in rows])
        for f in rows:
            liters = f.actual_liters if f.actual_liters is not None else f.liters
            add("fuel", f.id, _day(f.completed_at or f.issued_at or f.created_at), f"Fuel {f.plate_number}",
                _join(who.get(f.user_id), f"{float(liters):,.2f} L" if liters is not None else None, f.city),
                amount=_num(f.actual_price), flow="cost", status=f.status,
                path="/dashboard/admin/fuel-consumption", counted=f.actual_price is not None)

    def budgets():
        from app.models.trip_expense import TripExpense as X

        rows = db.query(X).filter(X.trip_id == t.id).all()
        who = _emp_names(db, [x.employee_id for x in rows])
        for x in rows:
            budget = (x.kind or "") == "budget"
            amt = (x.released_amount if x.released_amount is not None else x.budget_total) if budget else (
                x.reimburse_amount if x.reimburse_amount is not None else x.allowed_total)
            add("trip_expense", x.id, _day(x.released_at or x.submitted_at or x.created_at),
                "Trip budget" if budget else "Expense report", _join(who.get(x.employee_id), x.purpose),
                amount=_num(amt), flow="cost" if budget and x.released_at else "info", status=x.status,
                path="/dashboard/approvals?tab=trip_expense", counted=budget and x.released_at is not None)

    def charges():
        from app.models.trip_charge import TripCharge as C
        from app.models.trip_charge import TripChargeAllocation as A

        for c in db.query(C).filter(C.trip_id == t.id).all():
            allocs = db.query(A).filter(A.trip_charge_id == c.id).all()
            who = _emp_names(db, [a.employee_id for a in allocs])
            split = ", ".join(f"{who.get(a.employee_id, '?')} {_peso(a.amount)}" for a in allocs)
            add("trip_charge", c.id, _day(c.incident_date),
                f"Trip charge: {(c.charge_type or '').replace('_', ' ').title()}",
                _join(c.item, c.description, split),
                amount=_num(c.chargeable_amount if c.chargeable_amount else c.total_amount),
                status=c.status, path="/dashboard/admin/trip-charges")

    def incidents():
        from app.models.driver_monitoring import DriverIncident as I

        rows = db.query(I).filter(I.trip_id == t.id).all()
        who = _emp_names(db, [i.employee_id for i in rows])
        for i in rows:
            dmg = i.actual_damage if i.actual_damage is not None else i.estimated_damage
            add("incident", i.id, _day(i.incident_date), "Incident",
                _join(who.get(i.employee_id), i.particulars), amount=_num(dmg), status=i.status,
                path="/dashboard/admin/driver-monitoring")

    def blocked():
        from app.models.blocked_shipment import BlockedShipment as B

        if not shipments:
            return
        for b in db.query(B).filter(B.shipment_no.in_(shipments)).all():
            add("blocked", b.id, _day(b.blocked_at), f"Shipment {b.shipment_no} blocked",
                _join(b.reason, f"unblocked {_day(b.unblocked_at)}: {b.unblock_reason or ''}" if b.unblocked_at else None),
                status="unblocked" if b.unblocked_at else "blocked")

    for type_, fn in [("trip", life), ("review", review), ("correction", corrections), ("rate", rate),
                      ("fuel", fuel), ("trip_expense", budgets), ("trip_charge", charges),
                      ("incident", incidents), ("blocked", blocked)]:
        run(type_, fn)

    header = {
        "title": f"Trip {ref}",
        "subtitle": _join(_day(t.start_time or t.created_at), plate, customer, t.trip_category),
        "status": _status(t.status),
        "facts": [
            {"label": "Driver", "value": names.get(t.driver_id) or "—"},
            {"label": "Helpers", "value": ", ".join(helpers) or "—"},
            {"label": "Shipments", "value": ", ".join(shipments) or "—"},
        ],
        "links": [
            {"kind": "vehicle", "id": t.vehicle_unit_id, "label": plate} if t.vehicle_unit_id else None,
            {"kind": "customer", "id": t.customer_id, "label": customer} if t.customer_id else None,
        ],
    }
    header["links"] = [x for x in header["links"] if x]
    return _result("trip", header, TRIP_TYPES, "cost", items, skipped, date_from, date_to)


CUSTOMER_TYPES = {"trip": "Trips"}


def _customer(db, id_, date_from, date_to):
    from app.models.customer import Customer
    from app.models.trips import Trip
    from app.models.vehicle_unit import VehicleUnit

    c = db.get(Customer, id_)
    if c is None:
        raise HTTPException(status_code=404, detail="Customer not found.")
    items, add = _collector()
    skipped: list[str] = []
    notes: list[str] = []
    ids = [c.id] + [i for (i,) in db.query(Customer.id).filter(Customer.parent_id == c.id)]

    def trips():
        q = (
            db.query(Trip, VehicleUnit.plate_number)
            .outerjoin(VehicleUnit, VehicleUnit.id == Trip.vehicle_unit_id)
            .options(load_only(Trip.id, Trip.ticket_no, Trip.trip_code, Trip.shipment_numbers, Trip.status,
                               Trip.start_time, Trip.created_at, Trip.driver_id, Trip.trip_category))
            .filter(Trip.customer_id.in_(ids))
        )
        # Trip dates are UTC; pad a day each side, _finish trims to PH dates.
        if date_from:
            q = q.filter(Trip.created_at >= datetime.combine(date_from - timedelta(days=1), time.min))
        if date_to:
            q = q.filter(Trip.created_at < datetime.combine(date_to + timedelta(days=2), time.min))
        rows = q.order_by(Trip.id.desc()).limit(CUSTOMER_TRIP_CAP + 1).all()
        if len(rows) > CUSTOMER_TRIP_CAP:
            rows = rows[:CUSTOMER_TRIP_CAP]
            notes.append(f"Showing the newest {CUSTOMER_TRIP_CAP} trips. Pick dates to see older ones.")
        who = _user_names(db, [t.driver_id for t, _ in rows])
        for t, plate in rows:
            add("trip", t.id, _day(t.start_time or t.created_at),
                f"Trip {t.ticket_no or t.trip_code or '#' + str(t.id)}",
                _join(plate, who.get(t.driver_id), t.trip_category,
                      f"Shipment {t.shipment_numbers}" if t.shipment_numbers else None),
                status=_status(t.status), path=f"/dashboard/transactions?trip_id={t.id}")

    _source(db, CUSTOMER_TYPES, skipped)("trip", trips)
    header = {
        "title": c.name,
        "subtitle": _join(c.code, None if c.is_active else "inactive",
                          f"{len(ids) - 1} branch{'es' if len(ids) != 2 else ''}" if len(ids) > 1 else None),
        "status": None,
        "facts": [
            {"label": "Contact", "value": c.contact_person or "—"},
            {"label": "Phone", "value": c.phone or "—"},
        ],
    }
    return _result("customer", header, CUSTOMER_TYPES, "none", items, skipped, date_from, date_to, notes)


SUPPLIER_TYPES = {"expense": "Finance expenses"}
UNPAID = ("rejected", "cancelled", "voided", "draft", "returned")


def _expense_row(add, e, path_q=True):
    st = (e.status or "").lower()
    add("expense", e.id, _day(e.date or e.encoded_date or e.created_at),
        f"Expense {e.expense_number or '#' + str(e.id)}",
        _join(e.particulars, e.category, f"Receipt {e.receipt_number}" if e.receipt_number else None,
              f"PO {e.po_number}" if e.po_number else None),
        amount=_num(e.amount), flow="cost", status=e.status,
        path=f"/dashboard/transactions?expense_id={e.id}" if path_q else None,
        counted=st not in UNPAID)


def _supplier(db, id_, date_from, date_to):
    from app.models.finance_expense import FinanceExpense as E
    from app.models.supplier import Supplier

    s = db.get(Supplier, id_)
    if s is None:
        raise HTTPException(status_code=404, detail="Supplier not found.")
    items, add = _collector()
    skipped: list[str] = []
    name = (s.name or "").strip()

    def expenses():
        if not name:
            return
        # Expenses keep the supplier as typed text: same name, any case.
        for e in db.query(E).filter(func.lower(func.trim(E.supplier)) == name.lower()).all():
            _expense_row(add, e)

    _source(db, SUPPLIER_TYPES, skipped)("expense", expenses)
    header = {
        "title": s.name,
        "subtitle": _join(s.category, s.supplier_type and s.supplier_type.title(), None if s.is_active else "inactive"),
        "status": None,
        "facts": [
            {"label": "Contact", "value": s.contact_person or "—"},
            {"label": "TIN", "value": s.tin or "—"},
            {"label": "VAT", "value": "Yes" if s.vat_registered else ("No" if s.vat_registered is False else "—")},
        ],
    }
    return _result("supplier", header, SUPPLIER_TYPES, "cost", items, skipped, date_from, date_to,
                   ["Matched by the supplier name typed on each expense."])


CA_TYPES = {"request": "Request", "deduction": "Deductions", "correction": "Corrections"}


def _cash_advance(db, id_, date_from, date_to):
    from app.models.cash_advance_correction import CashAdvanceCorrection as Corr
    from app.models.cash_advance_deduction_log import CashAdvanceDeductionLog as Log
    from app.models.cash_advance_request import CashAdvanceRequest as CA

    ca = db.get(CA, id_)
    if ca is None:
        raise HTTPException(status_code=404, detail="Cash advance not found.")
    items, add = _collector()
    skipped: list[str] = []
    run = _source(db, CA_TYPES, skipped)
    who = _emp_names(db, [ca.employee_id]).get(ca.employee_id) or _user_names(db, [ca.user_id]).get(ca.user_id)
    users = _user_names(db, [ca.requested_by_user_id, ca.approved_by_user_id, ca.released_by_user_id])
    amt = ca.approved_amount if ca.approved_amount is not None else ca.amount
    path = "/dashboard/approvals?tab=cash_advance"
    deducted = {"sum": 0.0}

    def request():
        add("request", "f", _day(ca.created_at), "Filed",
            _join(f"by {users.get(ca.requested_by_user_id)}", ca.reason, f"Needed {ca.date_needed}" if ca.date_needed else None),
            amount=_num(ca.amount), status="filed", path=path)
        if ca.approved_at:
            add("request", "a", _day(ca.approved_at), "Approved",
                _join(f"by {users.get(ca.approved_by_user_id)}" if ca.approved_by_user_id else None, ca.remarks),
                amount=_num(amt), status="approved", path=path)
        if ca.exception_requested_at:
            add("request", "x", _day(ca.exception_requested_at), "Exception requested",
                _join(_peso(ca.exception_amount), f"{ca.exception_pay_periods} pays" if ca.exception_pay_periods else None,
                      ca.exception_reason, ca.exception_remarks),
                status=ca.exception_status, path=path)
        if ca.released_at:
            add("request", "r", _day(ca.released_at), "Released",
                _join(f"by {users.get(ca.released_by_user_id)}" if ca.released_by_user_id else None, ca.release_reference),
                amount=_num(amt), flow="in", status="released", path=path, counted=True)
        if ca.is_archived:
            add("request", "z", _day(ca.archived_at), "Archived", None, status="archived")

    def deductions():
        for log in db.query(Log).filter(Log.cash_advance_request_id == ca.id).all():
            is_adj = (log.entry_type or "deduction") == "adjustment"
            if not is_adj:
                deducted["sum"] += float(log.amount or 0)
            add("deduction", log.id, _cutoff_end(log.payroll_cutoff_period) or _day(log.recorded_at),
                "Balance adjustment" if is_adj else "Payroll deduction",
                _join(_cutoff(log.payroll_cutoff_period), log.note),
                amount=_num(log.amount), flow="info" if is_adj else "out",
                status="adjustment" if is_adj else "deducted", path=path, counted=not is_adj)

    def corrections():
        for c in db.query(Corr).filter(Corr.cash_advance_request_id == ca.id).all():
            add("correction", c.id, _day(c.requested_at), f"Correction ({c.kind})",
                _join(c.reason, _cutoff(c.cutoff_period) if c.cutoff_period else None, c.decision_note),
                amount=_num(c.change if c.change is not None else c.amount), status=c.status,
                path="/dashboard/finance/ca-corrections")

    for type_, fn in [("request", request), ("deduction", deductions), ("correction", corrections)]:
        run(type_, fn)

    header = {
        "title": f"Cash advance {ca.reference_no or '#' + str(ca.id)}",
        "subtitle": _join(who, ca.reason),
        "status": ca.status,
        "facts": [
            {"label": "Amount", "value": _peso(amt)},
            {"label": "Per pay", "value": _peso(ca.deduction_per_pay_amount)},
            {"label": "Deducted so far", "value": _peso(deducted["sum"])},
        ],
        "links": [{"kind": "employee", "id": ca.employee_id, "label": who}] if ca.employee_id else [],
    }
    return _result("cash_advance", header, CA_TYPES, "inout", items, skipped, date_from, date_to)


EXPENSE_TYPES = {"expense": "Expense", "line": "Lines", "change": "Line changes"}


def _expense(db, id_, date_from, date_to):
    from app.models.expense_setup import ExpenseItemChange as Chg
    from app.models.finance_expense import FinanceExpense as E
    from app.models.finance_expense_item import FinanceExpenseItem as EI
    from app.models.vehicle_unit import VehicleUnit

    e = db.get(E, id_)
    if e is None:
        raise HTTPException(status_code=404, detail="Expense not found.")
    items, add = _collector()
    skipped: list[str] = []
    run = _source(db, EXPENSE_TYPES, skipped)
    path = f"/dashboard/finance/expenses?q={quote(e.expense_number or '')}"
    users = _user_names(db, [e.created_by_user_id, e.received_by_user_id, e.returned_by_user_id, e.paid_by_user_id])

    def by(uid):
        return f"by {users[uid]}" if uid in users else None

    def life():
        add("expense", "e", _day(e.encoded_date or e.created_at), "Encoded",
            _join(by(e.created_by_user_id), e.particulars, e.notes), amount=_num(e.amount), path=path)
        if e.date_countered:
            add("expense", "c", _day(e.date_countered), "Countered", _join(e.counter_number), path=path)
        if e.received_at:
            add("expense", "r", _day(e.received_at), "Received", by(e.received_by_user_id), path=path)
        if e.returned_at:
            add("expense", "t", _day(e.returned_at), "Returned",
                _join(by(e.returned_by_user_id), e.returned_reason), status="returned", path=path)
        if e.date_paid or e.paid_at:
            add("expense", "p", _day(e.date_paid or e.paid_at), "Paid",
                _join(by(e.paid_by_user_id), e.bank, f"Check {e.check_number}" if e.check_number else None),
                amount=_num(e.check_amount if e.check_amount is not None else e.amount), flow="cost",
                status="paid", path=path, counted=True)

    def lines():
        rows = db.query(EI, VehicleUnit.plate_number).outerjoin(VehicleUnit, VehicleUnit.id == EI.vehicle_id) \
            .filter(EI.expense_id == e.id).all()
        for it, plate in rows:
            add("line", it.id, _day(e.date or e.encoded_date or e.created_at),
                it.particulars or "Line",
                _join(f"{float(it.qty or 0):g} {it.unit or ''}".strip(), it.charged_to, plate, it.trip_ref),
                amount=_num(it.amount), path=path)

    def changes():
        for c in db.query(Chg).filter(Chg.expense_id == e.id).all():
            add("change", c.id, _day(c.changed_at), f"{c.item_label or 'Line'}: {c.field.replace('_', ' ')}",
                _join(f"{c.old_value or '—'} → {c.new_value or '—'}", c.step), path=path)

    for type_, fn in [("expense", life), ("line", lines), ("change", changes)]:
        run(type_, fn)

    header = {
        "title": f"Expense {e.expense_number or '#' + str(e.id)}",
        "subtitle": _join(e.supplier, e.category, e.payment_type),
        "status": e.status,
        "facts": [
            {"label": "Amount", "value": _peso(e.amount)},
            {"label": "Receipt", "value": e.receipt_number or "—"},
            {"label": "PO", "value": e.po_number or "—"},
        ],
    }
    return _result("expense", header, EXPENSE_TYPES, "cost", items, skipped, date_from, date_to)


TICKET_TYPES = {"ticket": "Ticket", "comment": "Comments"}


def _ticket(db, id_, date_from, date_to):
    from app.models.ticket import Ticket
    from app.models.ticket_comment import TicketComment

    t = db.get(Ticket, id_)
    if t is None:
        raise HTTPException(status_code=404, detail="Ticket not found.")
    items, add = _collector()
    skipped: list[str] = []
    run = _source(db, TICKET_TYPES, skipped)
    users = _user_names(db, [t.created_by_user_id, t.assigned_to_user_id])
    path = "/dashboard/tickets"

    def life():
        add("ticket", "o", _day(t.created_at), "Opened",
            _join(users.get(t.created_by_user_id) or t.requester_name, t.requester_company, t.description),
            status=t.status, path=path)
        try:
            history = json.loads(t.history) if t.history else []
        except ValueError:
            history = []
        for n, h in enumerate(history if isinstance(history, list) else []):
            if not isinstance(h, dict):
                continue
            add("ticket", f"h{n}", str(h.get("at") or h.get("date") or "")[:10] or None,
                str(h.get("action") or h.get("event") or "Updated").replace("_", " ").capitalize(),
                _join(h.get("by"), h.get("from") and f"{h.get('from')} → {h.get('to')}", h.get("note")), path=path)

    def comments():
        rows = db.query(TicketComment).filter(TicketComment.ticket_id == t.id).all()
        who = _user_names(db, [c.user_id for c in rows])
        for c in rows:
            add("comment", c.id, _day(c.created_at), f"Comment by {who.get(c.user_id, 'someone')}",
                (c.body or "")[:300], status="to customer" if c.to_customer else None, path=path)

    run("ticket", life)
    run("comment", comments)
    header = {
        "title": _join(t.ticket_no, t.title),
        "subtitle": _join(t.source, t.priority and f"{t.priority} priority"),
        "status": t.status,
        "facts": [
            {"label": "Opened by", "value": users.get(t.created_by_user_id) or t.requester_name or "—"},
            {"label": "Assigned to", "value": users.get(t.assigned_to_user_id) or "—"},
        ],
    }
    return _result("ticket", header, TICKET_TYPES, "none", items, skipped, date_from, date_to)


TIMELINES = {
    "employee": _employee,
    "vehicle": _vehicle,
    "trip": _trip,
    "customer": _customer,
    "supplier": _supplier,
    "cash_advance": _cash_advance,
    "expense": _expense,
    "ticket": _ticket,
}


@router.get("/{kind}/{item_id}")
def timeline(
    kind: str,
    item_id: int,
    date_from: date | None = None,
    date_to: date | None = None,
    db: Session = Depends(get_db),
    _user=Depends(require_superadmin),
):
    fn = TIMELINES.get(kind)
    if fn is None:
        raise HTTPException(status_code=404, detail="Unknown kind.")
    res = fn(db, item_id, date_from, date_to)
    res["kind"] = kind
    res["id"] = item_id
    res["header"].setdefault("links", [])
    return res
