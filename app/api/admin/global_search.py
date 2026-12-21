# app/api/admin/global_search.py
#
# Global search (the search box above the sidebar, Ctrl+K): one word or
# phrase matched anywhere (LIKE %term%) across the main records, grouped,
# each with a link to the page that lists it. The page opens filtered by
# the same term (?q=).
#
# Superadmin: everything. Admins: only the groups whose page they can open
# (the same role / Org Chart module rule as that page -- GROUP_ACCESS);
# expenses follow "Expenses they see", tickets are their own unless they
# have the Tickets grant.

from urllib.parse import quote

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import or_
from sqlalchemy.orm import Session, load_only

from app.core.database import get_db
from app.core.dependencies import get_current_user, has_editable_grant, require_role_or_module

router = APIRouter(prefix="/global-search", tags=["Global Search"])

# Who can search: superadmin and admins (for now).
SEARCH_ROLES = {"superadmin", "admin"}

# group -> (roles, module keys) of the page each result opens.
GROUP_ACCESS = {
    "employees": (["admin"], ["hris.employees"]),
    "users": ([], ["administrator.users"]),
    "applicants": (["admin", "hr"], ["hris.applicants"]),
    "trips": (["coordinator_admin", "office_admin"], ["trip_management.office_trip_review"]),
    "locations": (["admin", "coordinator_admin"], ["customers.customers"]),
    "customers": (["admin", "coordinator_admin"], ["customers.customers"]),
    "suppliers": (["admin", "coordinator_admin"], ["suppliers.suppliers"]),
    "vehicles": (["coordinator_admin"], ["fleet_management.vehicle_list"]),
    "expenses": ([], ["finance.finance_expenses"]),
}


def _role(user) -> str:
    return getattr(user.role, "value", user.role) or ""


def _allowed_groups(db, user) -> set:
    if _role(user) == "superadmin":
        return set(GROUP_ACCESS) | {"tickets"}
    from app.models.employee_module_access import EmployeeModuleAccess
    from app.models.employees import Employee
    from app.services.role_defaults import get_role_defaults

    allowed = {"tickets"}  # their own tickets at least
    # Same as their sidebar: their own Org Chart modules if set, else the
    # role's saved defaults, else the page's built-in roles.
    employee = db.get(Employee, user.employee_id) if user.employee_id else None
    granted = None
    if employee is not None and employee.has_custom_module_access:
        granted = {
            k for (k,) in db.query(EmployeeModuleAccess.module_key).filter(
                EmployeeModuleAccess.employee_id == employee.id
            )
        }
    else:
        defaults = get_role_defaults(db, _role(user))
        if defaults:
            granted = set(defaults["module_keys"])
    for key, (roles, modules) in GROUP_ACCESS.items():
        if granted is not None:
            if granted & set(modules):
                allowed.add(key)
            continue
        try:
            require_role_or_module(roles=roles, module_key=modules)(
                request=None, current_user=user, db=db
            )
            allowed.add(key)
        except HTTPException:
            pass
    return allowed


@router.get("/access")
def global_search_access(current_user=Depends(get_current_user)):
    """Whether the search box shows for this person."""
    return {"can_search": _role(current_user) in SEARCH_ROLES}


PER_GROUP = 8


def _like(term: str) -> str:
    # Typed % and _ are matched literally.
    escaped = term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"%{escaped}%"


def _any(columns, like):
    return or_(*[c.ilike(like, escape="\\") for c in columns])


def _join(*parts) -> str:
    return " · ".join(str(p) for p in parts if p not in (None, ""))


@router.get("")
def global_search(
    q: str = Query(..., min_length=1, max_length=100),
    db: Session = Depends(get_db),
    current_user=Depends(get_current_user),
):
    if _role(current_user) not in SEARCH_ROLES:
        raise HTTPException(status_code=403, detail="Global search is for admins.")
    from app.models.applicants import Applicant
    from app.models.customer import Customer
    from app.models.employees import Employee
    from app.models.finance_expense import FinanceExpense
    from app.models.stores import Store
    from app.models.supplier import Supplier
    from app.models.ticket import Ticket
    from app.models.trips import Trip
    from app.models.user import User
    from app.models.vehicle_unit import VehicleUnit
    from app.utils.timezone import utc_to_ph

    term = q.strip()
    if len(term) < 2:
        raise HTTPException(status_code=400, detail="Type at least 2 characters.")
    like = _like(term)
    qs = quote(term)
    groups = []
    allowed = _allowed_groups(db, current_user)
    is_superadmin = _role(current_user) == "superadmin"

    def add(key, label, rows, item, path_all):
        # Only groups whose page this person can open.
        if key not in allowed:
            return
        items = [item(r) for r in rows[:PER_GROUP]]
        if items:
            groups.append({
                "key": key,
                "label": label,
                "items": items,
                "more": len(rows) > PER_GROUP,
                "path_all": path_all,
            })

    # People
    emps = (
        db.query(Employee)
        .filter(_any([Employee.first_name, Employee.last_name, Employee.middle_name,
                      Employee.email, Employee.position, Employee.department], like))
        .order_by(Employee.last_name)
        .limit(PER_GROUP + 1)
        .all()
    )
    add("employees", "Employees", emps, lambda e: {
        "title": " ".join(p for p in [e.first_name, e.last_name] if p),
        "subtitle": _join(e.position, e.department, "inactive" if not e.is_active else None),
        "path": f"/dashboard/employees?q={quote(e.last_name or term)}",
        # Superadmin: their pay / money records (Employee Transactions).
        **({"action": {
            "label": "Transactions",
            "path": f"/dashboard/transactions?employee_id={e.id}&q={qs}",
        }} if is_superadmin else {}),
    }, f"/dashboard/employees?q={qs}")

    users = (
        db.query(User)
        .filter(_any([User.username, User.email], like))
        .order_by(User.username)
        .limit(PER_GROUP + 1)
        .all()
    )
    add("users", "Users", users, lambda u: {
        "title": u.username,
        "subtitle": _join(getattr(u.role, "value", u.role), u.email),
        "path": f"/dashboard/users?q={quote(u.username)}",
    }, f"/dashboard/users?q={qs}")

    apps = (
        db.query(Applicant)
        .filter(_any([Applicant.first_name, Applicant.last_name, Applicant.email,
                      Applicant.contact_number, Applicant.position_applied], like))
        .limit(PER_GROUP + 1)
        .all()
    )
    add("applicants", "Applicants", apps, lambda a: {
        "title": " ".join(p for p in [a.first_name, a.last_name] if p) or a.email,
        "subtitle": _join(a.position_applied, a.status),
        "path": f"/dashboard/applicants?q={quote(a.last_name or term)}",
    }, f"/dashboard/applicants?q={qs}")

    # Trips
    # ...or by the driver's name / username.
    driver_ids = (
        db.query(User.id)
        .outerjoin(Employee, Employee.id == User.employee_id)
        .filter(_any([User.username, Employee.first_name, Employee.last_name], like))
    )
    trips = (
        db.query(Trip)
        .filter(or_(
            _any([Trip.ticket_no, Trip.shipment_numbers, Trip.trip_code], like),
            Trip.driver_id.in_(driver_ids),
        ))
        .order_by(Trip.id.desc())
        .limit(PER_GROUP + 1)
        .all()
    )
    add("trips", "Trips", trips, lambda t: {
        "title": t.ticket_no or t.trip_code or f"Trip #{t.id}",
        "subtitle": _join(
            t.trip_code,
            t.driver.username if t.driver else None,
            utc_to_ph(t.start_time or t.created_at).strftime("%b %d, %Y") if (t.start_time or t.created_at) else None,
            getattr(t.status, "value", t.status),
        ),
        # A cancelled trip opens Cancelled Trips: who cancelled it and
        # which trip carries its shipment now.
        "path": (
            f"/dashboard/admin/cancelled-trips?q={quote(t.trip_code or term)}"
            if getattr(t.status, "value", t.status) == "CANCELLED"
            else f"/dashboard/office/trips?view=all&q={quote(t.trip_code or t.ticket_no or term)}"
        ),
    }, f"/dashboard/office/trips?view=all&q={qs}")

    # Locations, customers, suppliers
    stores = (
        db.query(Store)
        .filter(_any([Store.name, Store.address, Store.area, Store.outlet_number], like))
        .order_by(Store.name)
        .limit(PER_GROUP + 1)
        .all()
    )
    add("locations", "Locations", stores, lambda s: {
        "title": s.name,
        "subtitle": _join("Hub" if s.is_hub else None, "Supplier" if s.is_supplier else None,
                          s.area, s.address),
        "path": f"/dashboard/admin/stores?q={quote(s.name)}",
    }, f"/dashboard/admin/stores?q={qs}")

    customers = (
        db.query(Customer)
        .filter(_any([Customer.name, Customer.code, Customer.contact_person,
                      Customer.email, Customer.address], like))
        .order_by(Customer.name)
        .limit(PER_GROUP + 1)
        .all()
    )
    add("customers", "Customers", customers, lambda c: {
        "title": c.name,
        "subtitle": _join(c.code, c.contact_person, c.address),
        "path": "/dashboard/admin/customer-chart",
    }, "/dashboard/admin/customer-chart")

    suppliers = (
        db.query(Supplier)
        .filter(_any([Supplier.name, Supplier.contact_person, Supplier.email,
                      Supplier.phone, Supplier.address], like))
        .order_by(Supplier.name)
        .limit(PER_GROUP + 1)
        .all()
    )
    add("suppliers", "Suppliers", suppliers, lambda s: {
        "title": s.name,
        "subtitle": _join(s.contact_person, s.phone, s.address),
        "path": f"/dashboard/admin/suppliers?q={quote(s.name)}",
    }, f"/dashboard/admin/suppliers?q={qs}")

    # Fleet
    units = (
        db.query(VehicleUnit)
        .options(load_only(VehicleUnit.id, VehicleUnit.unit_code, VehicleUnit.plate_number,
                           VehicleUnit.description, VehicleUnit.is_active))
        .filter(_any([VehicleUnit.unit_code, VehicleUnit.plate_number,
                      VehicleUnit.description, VehicleUnit.cr_number, VehicleUnit.or_number], like))
        .limit(PER_GROUP + 1)
        .all()
    )
    add("vehicles", "Vehicles", units, lambda v: {
        "title": _join(v.unit_code, v.plate_number),
        "subtitle": _join(v.description, None if v.is_active else "inactive"),
        "path": f"/dashboard/admin/trip-maintenance?tab=units&q={quote(v.plate_number or v.unit_code or term)}",
        # Superadmin: everything recorded against this unit (Transactions).
        **({"action": {
            "label": "Transactions",
            "path": f"/dashboard/transactions?vehicle_id={v.id}&q={qs}",
        }} if is_superadmin else {}),
    }, f"/dashboard/admin/trip-maintenance?tab=units&q={qs}")

    # Finance
    from app.api.finance.expenses import _scoped as _expense_scope

    expenses = (
        _expense_scope(db.query(FinanceExpense), db, current_user)
        .filter(_any([FinanceExpense.supplier, FinanceExpense.receipt_number,
                      FinanceExpense.po_number, FinanceExpense.expense_number], like))
        .order_by(FinanceExpense.id.desc())
        .limit(PER_GROUP + 1)
        .all()
    )
    add("expenses", "Expenses", expenses, lambda x: {
        "title": _join(x.supplier, x.receipt_number) or f"Expense #{x.id}",
        "subtitle": _join(x.expense_number, x.date.strftime("%b %d, %Y") if x.date else None,
                          f"PO {x.po_number}" if x.po_number else None),
        "path": f"/dashboard/finance/expenses?q={quote(x.receipt_number or x.supplier or term)}",
    }, f"/dashboard/finance/expenses?q={qs}")

    # Tickets
    ticket_query = db.query(Ticket)
    if _role(current_user) != "superadmin" and not has_editable_grant(
        db, current_user, ["administrator.tickets"]
    ):
        # Without the Tickets grant: tickets they filed or are assigned to.
        ticket_query = ticket_query.filter(
            or_(
                Ticket.created_by_user_id == current_user.id,
                Ticket.assigned_to_user_id == current_user.id,
            )
        )
    tickets = (
        ticket_query
        .filter(_any([Ticket.ticket_no, Ticket.title, Ticket.description,
                      Ticket.requester_name, Ticket.requester_company], like))
        .order_by(Ticket.id.desc())
        .limit(PER_GROUP + 1)
        .all()
    )
    add("tickets", "Tickets", tickets, lambda t: {
        "title": t.title,
        "subtitle": _join(t.ticket_no, t.status, t.requester_name),
        "path": f"/dashboard/tickets?q={quote(t.ticket_no or t.title)}",
    }, f"/dashboard/tickets?q={qs}")

    return {"q": term, "groups": groups, "total": sum(len(g["items"]) for g in groups)}
