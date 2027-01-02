import json

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import case
from sqlalchemy.orm import Session

from app.core.database import get_db
from app.core.dependencies import require_role_or_module, require_superadmin, get_current_user
from app.models.user import User, UserRole
from app.models.employees import Employee
from app.models.employee_module_access import EmployeeModuleAccess
from app.models.role_module_default import RoleModuleDefault
from app.schemas.employee_module_access import ModuleAccessSet, RoleDefaultsSet
from app.services.payroll_scope import PAYROLL_MODULE, load_groups
from app.services.hub_scope import DASHBOARD_MODULE, TRIP_GROUPS, load_trip_groups
from app.services.role_defaults import (
    PER_PERSON_KEYS,
    get_role_defaults,
    role_value,
    serialize_row,
)

router = APIRouter(prefix="/employee-module-access", tags=["Employee Module Access"])

# Canonical assignable module/submodule structure. Keys must match
# MODULE_GROUPS in tpc_hris_frontend/src/constants/modules.js -- the
# Sidebar checks these same keys against an employee's granted set instead
# of the old hardcoded role arrays. "Dashboard" is intentionally excluded --
# it stays always-visible, not part of the assignable set. Within
# "administrator", "module_assignment" itself is deliberately NOT
# assignable -- granting it would let a non-superadmin grant themselves (or
# anyone) further access, a privilege-escalation loop -- it stays hardcoded
# superadmin-only.
MODULE_GROUPS = {
    "hris": [
        {
            "key": "attendance",
            # Sub-permissions within the Attendance page itself -- lets an
            # employee be granted just one of the two view modes instead
            # of the whole page (see AttendanceList.jsx's canSeeListView /
            # canSeeGridView on the frontend).
            "children": ["attendance_list_view", "attendance_grid_view"],
        },
        # Leave approvals come only from the Org Chart (a unit with Leave
        # ticked) -- there's no assignable "leave" module any more.
        # hr_approve: approves new hires (final Convert to Employee, with the
        # rate) and Work History changes; sees / fills rates except the
        # Admin department (superadmin-only) -- app/services/hr_approvals.py.
        {"key": "employees", "children": ["hr_approve"]},
        "applicants",
        "questionnaire",
        "schedule_templates",
        # Attendance locations + perimeters, each employee's assigned
        # locations and minimum hours of duty (app/api/attendance_locations.py).
        "attendance_locations",
        # Every employee's SSS / PhilHealth / Pag-IBIG / TIN and which
        # contributions payroll deducts (app/api/gov_contributions.py).
        "government_contributions",
        # SSS / Pag-IBIG loans payroll pays down (app/api/loan_amortization.py).
        # Was finance.loan_amortization; migration i7a8b9c0d1e3 moved the grants.
        "loan_amortization",
        # Trip days / eligible working days per driver and helper
        # (app/services/driver_utilization.py).
        "driver_utilization",
        # Confidential data (app/services/confidential.py), not pages:
        # Reveal shows a full bank / ID number (each reveal is logged);
        # View personal data shows those on employee screens. Everyone
        # always sees their own. view_pay is kept so old grants still
        # save, but it no longer counts: pay is superadmin-only.
        "reveal_ids",
        "view_pay",
        "view_personal",
    ],
    "payroll": [
        {
            "key": "payroll",
            # Payroll steps (app/api/payroll/payroll_runs.py) -- who
            # prepares, who approves, who locks/pays, and who edits the
            # government contributions after For Review. Role never
            # grants these; only ticking them here does (superadmin
            # always can).
            "children": [
                "payroll_prepare",
                "payroll_approve",
                "payroll_contributions",
                "payroll_release",
            ],
        },
        "payroll_cutoffs",
        "contribution_tables",
        # Incentive Policies page (sample UI for now).
        "incentive_policies",
        # Incentive Runs page: paying incentives out apart from payroll
        # (app/api/payroll/incentive_runs.py). The steps on a run still
        # follow the Payroll ticks (Prepare / Approve / Release).
        "incentive_runs",
        # Incentive Reports (app/api/payroll/incentive_reports.py): made at
        # 4 AM on a program's release date. The module = view + approve /
        # reject / edit rows (Can edit); Final confirm = the trip
        # coordinator passes it to Finance; Release = Finance pays it out.
        {
            "key": "incentive_reports",
            "children": ["incentive_reports_confirm", "incentive_reports_release"],
        },
    ],
    "trip_management": [
        # Assigned/Active trip monitoring, with each active trip's live
        # driver-triggered step (Checkout, Arrived, Unloading,
        # Delivered, Checkin) -- see app/api/admin/trips.py's
        # /assigned and /active endpoints (module_key
        # trip_management.trip_dashboard). Distinct from the always-
        # visible top-level "Dashboard" nav group (Overview/home page).
        "trip_dashboard",
        # Monthly Coca-Cola delivery report (app/api/admin/delivery_summary.py).
        "delivery_summary",
        "trips",
        "office_trip_review",
        # Correction Requests / History: request a change to a finished
        # trip (Finance approves -- app/api/admin/trip_corrections.py).
        "trip_corrections",
        # Renamed from "trip_bypass" -- this is dispatch (assigning a
        # driver/vehicle/hub to start a trip), now called Trip
        # Assignment. The name "trip_bypass" now belongs to the
        # separate feature below (acting as a driver on a stuck trip).
        # Trip Dispatch; child: change the driver self-dispatch cut-off
        # time (app/services/self_dispatch.py).
        # one_off_rate: set a one-off / special trip rate (role never
        # grants it; superadmin always -- app/api/driver/trips.py).
        {"key": "trip_assignment", "children": ["self_dispatch_time", "one_off_rate"]},
        # Route Rides page (rides are also assigned from Trip Assignment).
        "route_rides",
        # Cancelled Trips: who cancelled each trip and where its shipment
        # number went (app/api/admin/cancelled_trips.py).
        "cancelled_trips",
        "trip_categories",
        # Preset trip budget per lane (app/api/admin/lane_budgets.py):
        # ops / dispatch edit, Accounting views.
        "lane_budgets",
        # Origins (hubs/yards a driver dispatches from) -- see
        # app/api/admin/origins.py. Still Store rows (Store.is_hub =
        # True), just given their own management page here instead of
        # being a buried checkbox on the Customers page.
        "origins",
        # Retired: the old empty "Trip Dispatch" menu item (dispatching is
        # trip_assignment, now labeled Trip Dispatch). Kept so employees
        # who still have it saved can be edited without an error.
        "daily_dispatch",
        # Lets superadmin (always) or a specifically granted employee
        # perform any step of a driver's trip on their behalf -- e.g.
        # uploading a forgotten POD photo -- bypassing the ownership and
        # geofence checks a real driver's own phone would hit (see
        # app/api/admin/trip_bypass.py).
        "trip_bypass_actions",
        # Enter trips by hand (app/api/admin/trip_manual_entries.py);
        # approving them stays superadmin-only.
        "trip_manual_entries",
        # Shortages and accidents (app/api/admin/trip_charges.py).
        {
            "key": "trip_charges",
            "children": ["trip_charges_note", "trip_charges_approve"],
        },
        # Driver Availability + Daily Driver Monitoring
        # (app/api/admin/driver_monitoring.py): Operations act on no
        # check-out; child = HR verification (Confirm / Return / Incident).
        {"key": "driver_monitoring", "children": ["driver_monitoring_hr"]},
    ],
    "customers": ["customers"],
    "suppliers": ["suppliers"],
    "fleet_management": [
        "vehicle_list",
        "vehicle_maintenance",
        "truck_types",
        # Truck Utilization's base days (app/services/fleet_status.py).
        "utilization_settings",
        # Driver fuel requests (app/api/fuel_requests.py).
        # fuel_correct: Finance corrects the receipt's liters / amount
        # (ticked per person; superadmin always).
        {"key": "fuel_requests", "children": ["fuel_correct"]},
        # Fuel Consumption report (app/services/fuel_consumption.py):
        # fleet manager, finance, management.
        "fuel_consumption",
        # Older tick for Stock Issuance (the page moved to Finance); still
        # works, no longer shown on the Org Chart.
        "stock_issuance",
    ],
    # trip_expenses: drivers' trip budgets / expense reports -- release,
    # review and settle (app/api/trip_expenses.py).
    "finance": ["finance_trips",
                # Expenses steps (app/services/expense_steps.py): Create
                # and Receive are ticked per person; Pay is the Finance
                # head (or superadmin).
                {"key": "finance_expenses", "children": ["expense_create", "expense_receive"]},
                # Expense setup (app/api/finance/expense_setup.py).
                "expense_categories", "cost_centers", "expense_particulars",
                # Monthly summary (app/services/expense_summary.py).
                "expense_summary",
                # Close / reopen a month (app/services/closing_period.py).
                # Ticked per person; superadmin always.
                "closing_period",
                # Stock items kept by the stock keeper, issued to trucks
                # (app/api/finance/stock_issuance.py). The older Fleet
                # Management tick above still works.
                "stock_issuance",
                "cash_advance", "bank_master", "trip_expenses", "cash_advance_corrections"],
    # Inventory (app/api/inventory.py): stock on hand, receiving from
    # supplier delivery receipts, transfers / releases / returns /
    # count adjustments, empties on deposit, items and locations.
    "inventory": ["stock", "receiving", "moves", "empties", "setup"],
    "administrator": [
        "users",
        "hierarchy",
        "role_access",
        "cash_advance_settings",
        "holidays",
        # Minimum daily wage by effective date (app/api/minimum_wages.py).
        "minimum_wage",
        "error_logs",
        "tickets",
        "settings",
        # Check a photo is an original system photo (app/api/photo_verify.py).
        "photo_verification",
        # Access Review: pick a person, see every page they can open.
        "access_review",
    ],
}


def _flatten_submodule_keys(submodules: list) -> list[str]:
    """Each entry in a MODULE_GROUPS list is either a plain key string, or
    a {"key": ..., "children": [...]} dict for a submodule with its own
    sub-permissions (see "attendance" above) -- flatten both shapes into a
    single list of assignable key strings."""
    keys: list[str] = []
    for sub in submodules:
        if isinstance(sub, dict):
            keys.append(sub["key"])
            keys.extend(sub.get("children", []))
        else:
            keys.append(sub)
    return keys


ALL_MODULE_KEYS = {
    f"{group}.{sub}"
    for group, subs in MODULE_GROUPS.items()
    for sub in _flatten_submodule_keys(subs)
}

DEPARTMENT_ORDER = [
    "Admin",
    "Yard",
    "Motorpool",
    "Dumptruck",
    "Labor",
    "CdcDriver",
    "CdcHelper",
    "CpdcDriver",
    "CpdcHelper",
    "WingvanDriver",
]


@router.get("/modules")
def get_module_definitions(current_user: User = Depends(require_superadmin)):
    return MODULE_GROUPS


@router.get("/employees")
def list_employees_with_access(
    department: str | None = Query(None),
    db: Session = Depends(get_db),
    current_user: User = Depends(require_superadmin),
):
    query = db.query(Employee).filter(Employee.is_active == 1)
    if department:
        query = query.filter(Employee.department == department)

    order = case(
        {dept: i for i, dept in enumerate(DEPARTMENT_ORDER)},
        value=Employee.department,
        else_=len(DEPARTMENT_ORDER),
    )
    employees = query.order_by(order, Employee.last_name.asc()).all()

    employee_ids = [e.id for e in employees]
    grants_by_employee: dict[int, list[str]] = {}
    read_only_by_employee: dict[int, list[str]] = {}
    if employee_ids:
        rows = (
            db.query(EmployeeModuleAccess)
            .filter(EmployeeModuleAccess.employee_id.in_(employee_ids))
            .all()
        )
        for row in rows:
            grants_by_employee.setdefault(row.employee_id, []).append(row.module_key)
            if not row.can_edit:
                read_only_by_employee.setdefault(row.employee_id, []).append(
                    row.module_key
                )

    return [
        {
            "id": emp.id,
            "first_name": emp.first_name,
            "last_name": emp.last_name,
            "department": emp.department,
            "position": emp.position,
            "module_keys": grants_by_employee.get(emp.id, []),
            "read_only_keys": read_only_by_employee.get(emp.id, []),
            "has_custom_access": emp.has_custom_module_access,
        }
        for emp in employees
    ]


@router.put("/{employee_id}")
def set_employee_module_access(
    employee_id: int,
    payload: ModuleAccessSet,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_superadmin),
):
    employee = db.query(Employee).filter(Employee.id == employee_id).first()
    if not employee:
        raise HTTPException(status_code=404, detail="Employee not found.")

    invalid = [k for k in payload.module_keys if k not in ALL_MODULE_KEYS]
    if invalid:
        raise HTTPException(
            status_code=400, detail=f"Unknown module key(s): {', '.join(invalid)}"
        )

    # View-only keys: from the request, or (when not sent) whatever each
    # key already had, so a save that doesn't know about view-only never
    # silently turns it off.
    if payload.read_only_keys is not None:
        read_only = set(payload.read_only_keys) & set(payload.module_keys)
    else:
        read_only = {
            row.module_key
            for row in db.query(EmployeeModuleAccess).filter(
                EmployeeModuleAccess.employee_id == employee_id,
                EmployeeModuleAccess.can_edit.is_(False),
            )
        }

    # Payroll groups: from the request, else what the Payroll grant had.
    if payload.payroll_groups is not None:
        payroll_groups = sorted({g.strip() for g in payload.payroll_groups if g and g.strip()})
    else:
        existing = (
            db.query(EmployeeModuleAccess.payroll_groups)
            .filter(
                EmployeeModuleAccess.employee_id == employee_id,
                EmployeeModuleAccess.module_key == PAYROLL_MODULE,
            )
            .first()
        )
        payroll_groups = load_groups(existing[0]) if existing else []

    # Dashboard CDC / CPDC: from the request, else what the Dashboard grant had.
    if payload.trip_groups is not None:
        trip_groups = sorted({g for g in payload.trip_groups if g in TRIP_GROUPS})
    else:
        existing_groups = (
            db.query(EmployeeModuleAccess.trip_groups)
            .filter(
                EmployeeModuleAccess.employee_id == employee_id,
                EmployeeModuleAccess.module_key == DASHBOARD_MODULE,
            )
            .first()
        )
        trip_groups = load_trip_groups(existing_groups[0]) if existing_groups else []

    # View all vs only their own: from the request, else what each key had.
    if payload.view_all_keys is not None:
        view_all = set(payload.view_all_keys) & set(payload.module_keys)
    else:
        view_all = {
            row.module_key
            for row in db.query(EmployeeModuleAccess).filter(
                EmployeeModuleAccess.employee_id == employee_id,
                EmployeeModuleAccess.view_scope == "all",
            )
        }

    # Full replace -- simplest semantics for a checkbox grid saved per row.
    db.query(EmployeeModuleAccess).filter(
        EmployeeModuleAccess.employee_id == employee_id
    ).delete()

    for key in set(payload.module_keys):
        db.add(
            EmployeeModuleAccess(
                employee_id=employee_id,
                module_key=key,
                can_edit=key not in read_only,
                view_scope="all" if key in view_all else None,
                granted_by_user_id=current_user.id,
                payroll_groups=(
                    json.dumps(payroll_groups)
                    if key == PAYROLL_MODULE and payroll_groups
                    else None
                ),
                trip_groups=(
                    json.dumps(trip_groups) if key == DASHBOARD_MODULE and trip_groups else None
                ),
            )
        )

    # Marks this employee as customized -- from now on the Sidebar uses
    # ONLY these granted keys for the assignable groups, ignoring their
    # role, even if the set saved here is empty (deliberately locking them
    # out rather than falling back to role defaults).
    employee.has_custom_module_access = True

    db.commit()

    return {
        "employee_id": employee_id,
        "module_keys": sorted(set(payload.module_keys)),
        "read_only_keys": sorted(read_only & set(payload.module_keys)),
        "payroll_groups": payroll_groups if PAYROLL_MODULE in payload.module_keys else [],
        "view_all_keys": sorted(view_all),
        "trip_groups": trip_groups if DASHBOARD_MODULE in payload.module_keys else [],
        "has_custom_access": True,
    }


@router.delete("/{employee_id}")
def reset_employee_module_access(
    employee_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_superadmin),
):
    """Clears an employee's custom module access entirely and reverts them
    to their role's default access -- undoes set_employee_module_access."""
    employee = db.query(Employee).filter(Employee.id == employee_id).first()
    if not employee:
        raise HTTPException(status_code=404, detail="Employee not found.")

    db.query(EmployeeModuleAccess).filter(
        EmployeeModuleAccess.employee_id == employee_id
    ).delete()
    employee.has_custom_module_access = False

    db.commit()

    return {"employee_id": employee_id, "module_keys": [], "has_custom_access": False}


# =====================================================================
# ROLE DEFAULTS (Administrator -> Role Access)
# =====================================================================
# Roles whose defaults can be set (superadmin always has everything).
EDITABLE_ROLES = [r.value for r in UserRole if r != UserRole.SUPERADMIN]


def _role_counts(db: Session) -> dict:
    """{role: {"following": n, "custom": n}} -- active people with a login,
    by whether they follow the role's defaults or have their own."""
    rows = (
        db.query(User.role, Employee.has_custom_module_access)
        .join(Employee, Employee.id == User.employee_id)
        .filter(Employee.is_active == 1)
        .all()
    )
    counts: dict[str, dict[str, int]] = {}
    for role, custom in rows:
        bucket = counts.setdefault(role_value(role), {"following": 0, "custom": 0})
        bucket["custom" if custom else "following"] += 1
    return counts


@router.get("/role-defaults")
def list_role_defaults(
    db: Session = Depends(get_db),
    current_user: User = Depends(require_superadmin),
):
    """Every configured role's default modules (roles not listed keep the
    built-in defaults), plus how many people follow each role."""
    rows = db.query(RoleModuleDefault).all()
    return {
        "roles": {row.role: serialize_row(row) for row in rows},
        "counts": _role_counts(db),
        "editable_roles": EDITABLE_ROLES,
        "per_person_keys": sorted(PER_PERSON_KEYS),
    }


@router.get("/role-defaults/{role}/people")
def list_role_people(
    role: str,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_superadmin),
):
    """Role Access counts, clicked: the active people with this role who
    follow its defaults, and those with their own access (with their
    granted / view-only keys, so the page can show what differs)."""
    rows = (
        db.query(User, Employee)
        .join(Employee, Employee.id == User.employee_id)
        .filter(Employee.is_active == 1)
        .order_by(Employee.first_name.asc(), Employee.last_name.asc())
        .all()
    )
    people = [(u, e) for u, e in rows if role_value(u.role) == role]
    custom_ids = [e.id for _, e in people if e.has_custom_module_access]
    grants: dict[int, list[str]] = {}
    read_only: dict[int, list[str]] = {}
    for row in db.query(EmployeeModuleAccess).filter(
        EmployeeModuleAccess.employee_id.in_(custom_ids or [0])
    ):
        grants.setdefault(row.employee_id, []).append(row.module_key)
        if not row.can_edit:
            read_only.setdefault(row.employee_id, []).append(row.module_key)

    def person(u: User, e: Employee) -> dict:
        return {
            "employee_id": e.id,
            "user_id": u.id,
            "name": " ".join(f"{e.first_name or ''} {e.last_name or ''}".split()),
            "username": u.username,
            "position": e.position,
            "department": e.department,
        }

    return {
        "role": role,
        "following": [person(u, e) for u, e in people if not e.has_custom_module_access],
        "custom": [
            {
                **person(u, e),
                "module_keys": sorted(grants.get(e.id, [])),
                "read_only_keys": sorted(read_only.get(e.id, [])),
            }
            for u, e in people
            if e.has_custom_module_access
        ],
    }


@router.put("/role-defaults/{role}")
def set_role_defaults(
    role: str,
    payload: RoleDefaultsSet,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_superadmin),
):
    """Save a role's default modules. Applies right away to everyone with
    the role who has no custom access, and to anyone added later."""
    if role not in EDITABLE_ROLES:
        raise HTTPException(status_code=400, detail="That role's access can't be changed.")
    invalid = [k for k in payload.module_keys if k not in ALL_MODULE_KEYS]
    if invalid:
        raise HTTPException(
            status_code=400, detail=f"Unknown module key(s): {', '.join(invalid)}"
        )
    # Per-person actions (payroll steps, approving trip charges) are left
    # out -- they only ever come from a person's own grant.
    keys = sorted(set(payload.module_keys) - PER_PERSON_KEYS)
    read_only = sorted(set(payload.read_only_keys) & set(keys))

    row = db.get(RoleModuleDefault, role)
    if row is None:
        row = RoleModuleDefault(role=role)
        db.add(row)
    row.module_keys = json.dumps(keys)
    row.read_only_keys = json.dumps(read_only)
    row.updated_by_user_id = current_user.id
    db.commit()
    db.refresh(row)
    return serialize_row(row)


@router.delete("/role-defaults/{role}")
def reset_role_defaults(
    role: str,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_superadmin),
):
    """Back to the built-in defaults for that role."""
    row = db.get(RoleModuleDefault, role)
    if row is not None:
        db.delete(row)
        db.commit()
    return {"role": role, "configured": False}


@router.get("/mine")
def get_my_module_access(
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Which submodules the logged-in user's own employee record has been
    granted -- consumed by the frontend Sidebar to decide what to show for
    non-superadmin roles.

    has_custom_access distinguishes "superadmin has never configured this
    employee, use their role's default access" (False) from "superadmin
    has explicitly set this employee's access -- use ONLY module_keys,
    even if it's empty" (True). Without that flag, an employee explicitly
    locked out of everything would be indistinguishable from one who was
    simply never configured, and would incorrectly fall back to their
    role's full default access."""
    return access_for_user(db, current_user)


def access_for_user(db: Session, current_user: User) -> dict:
    """A user's module access, as /mine returns it (also Access Review)."""
    employee = (
        db.query(Employee).filter(Employee.id == current_user.employee_id).first()
        if current_user.employee_id
        else None
    )
    # No custom access: the role's saved defaults (Role Access), if any.
    # has_custom_access stays False -- it still means "their own grants"
    # (older app builds rely on that); uses_role_defaults says to use
    # module_keys as the role's set.
    if not employee or not employee.has_custom_module_access:
        defaults = get_role_defaults(db, current_user.role)
        if defaults is not None:
            return {
                "module_keys": sorted(defaults["module_keys"]),
                "read_only_keys": sorted(defaults["read_only_keys"]),
                "has_custom_access": False,
                "uses_role_defaults": True,
            }
    if not employee:
        return {"module_keys": [], "has_custom_access": False, "uses_role_defaults": False}

    rows = (
        db.query(EmployeeModuleAccess)
        .filter(EmployeeModuleAccess.employee_id == employee.id)
        .all()
    )
    return {
        "module_keys": [r.module_key for r in rows],
        "read_only_keys": [r.module_key for r in rows if not r.can_edit],
        "has_custom_access": employee.has_custom_module_access,
        "uses_role_defaults": False,
    }


# =========================
# ACCESS REVIEW
# =========================
# Superadmin, or anyone granted Administrator -> Access Review on the Org
# Chart: pick a person and see every page they can open, and why (their
# own grants, their role's defaults, or Org Chart approver pages). Read
# only -- changing access stays on the Org Chart / Role Access.
_require_access_review = require_role_or_module(
    roles=["superadmin"], module_key="administrator.access_review"
)


@router.get("/review/people")
def access_review_people(
    db: Session = Depends(get_db),
    current_user: User = Depends(_require_access_review),
):
    """Every login account, for the person picker."""
    rows = (
        db.query(User, Employee)
        .outerjoin(Employee, Employee.id == User.employee_id)
        .order_by(Employee.last_name.is_(None), Employee.last_name, User.username)
        .all()
    )
    return [
        {
            "user_id": u.id,
            "username": u.username,
            "name": f"{e.first_name} {e.last_name}" if e else u.username,
            "role": role_value(u.role),
            "department": e.department if e else None,
            "position": e.position if e else None,
            "is_active": bool(u.is_active),
        }
        for u, e in rows
    ]


@router.get("/review/people/{user_id}")
def access_review_person(
    user_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(_require_access_review),
):
    """One person's access: role, where it comes from, granted module keys
    (view-only ones), and what they approve as an Org Chart head."""
    from app.services.approval_chain import my_approver_kinds

    user = db.get(User, user_id)
    if not user:
        raise HTTPException(status_code=404, detail="User not found.")
    access = access_for_user(db, user)
    role = role_value(user.role)
    source = (
        "superadmin"
        if role == "superadmin"
        else "custom"
        if access.get("has_custom_access")
        else "role_defaults"
        if access.get("uses_role_defaults")
        else "built_in"
    )
    employee = db.get(Employee, user.employee_id) if user.employee_id else None
    return {
        "user_id": user.id,
        "username": user.username,
        "name": f"{employee.first_name} {employee.last_name}" if employee else user.username,
        "department": employee.department if employee else None,
        "position": employee.position if employee else None,
        "is_active": bool(user.is_active),
        "role": role,
        "source": source,
        "module_keys": access.get("module_keys", []),
        "read_only_keys": access.get("read_only_keys", []),
        "approver_kinds": my_approver_kinds(db, user),
    }
