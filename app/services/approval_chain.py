# app/services/approval_chain.py
#
# Org-chart approval routing for Cash Advance, Overtime, Attendance,
# Leave and Fuel Requests -- and whose "For me" a trip is at each approval
# step (trips_for_me).
#
# Each org unit's head can be ticked as an approver per type (OrgUnit.
# approves). A request climbs the org chart from the employee's own unit
# and stops at every head who has that type ticked -- e.g. Motorpool ->
# Motorpool Head -> Admins: if both heads approve overtime, the Motorpool
# Head approves first and then it passes to the Admins head; if Admins
# has overtime unticked, the Motorpool Head's approval finishes it.
#
# A head's own request starts one layer up (nobody approves their own).
# An empty chain means "not set up on the org chart" -- callers then fall
# back to the old Reporting Hierarchy / superadmin behaviour.

import json
from datetime import date, datetime, timedelta

from sqlalchemy.orm import Session

from app.models.employees import Employee
from app.models.org_unit import OrgUnit
from app.models.user import User
from app.utils.timezone import utc_to_ph
from app.utils.user_display import display_name

# "work_report": people under this head report their work accomplished
# (text + photo/video) at time out; no proof -> this head reviews it.
# "fuel_request": heads approve a driver's fuel request before the
# coordinator issues the fuel code (app/api/fuel_requests.py).
APPROVAL_KINDS = (
    "cash_advance",
    "overtime",
    "attendance",
    "leave",
    "work_report",
    "fuel_request",
    # Drivers' trip budgets (app/api/trip_expenses.py): heads approve
    # before Finance releases the money.
    "trip_expense",
    # A different time in / out for one date (app/api/schedule_changes.py).
    "schedule_change",
    # Trip approval steps: who a trip is "For me" at each step, by its
    # driver's place on the chart. Others with access can still approve.
    "trip_coordinator",
    "trip_office",
    "trip_finance",
    # Changing the helpers on a trip on the road (a Trip Correction):
    # climbs from the driver's unit (app/api/admin/trip_corrections.py).
    "trip_helper_change",
    # A loan (or a change to one) entered on Finance -> Loan Amortization:
    # climbs from the encoder's unit (app/api/loan_amortization.py).
    "loan_amortization",
    # Not an approval: the unit's head may file fuel requests for yard
    # units with no assigned driver (e.g. Motorpool head). Their request
    # then goes to the nearest head above with "fuel_request" ticked.
    "yard_fuel",
)


def load_json_list(value) -> list:
    if not value:
        return []
    try:
        data = json.loads(value)
    except (TypeError, ValueError):
        return []
    return data if isinstance(data, list) else []


def unit_approves(unit: OrgUnit) -> set:
    return {k for k in load_json_list(unit.approves) if k in APPROVAL_KINDS}


def _role(user: User | None) -> str | None:
    if not user:
        return None
    return user.role.value if hasattr(user.role, "value") else str(user.role)


def _match_strength(unit: OrgUnit, employee: Employee | None, user: User | None) -> int:
    """How specifically this unit's rules pick the person: 4 named,
    3 position, 2 department, 1 role, 0 not a member."""
    if employee is not None:
        if employee.id in {int(i) for i in load_json_list(unit.member_employee_ids)}:
            return 4
        positions = {str(p).strip().lower() for p in load_json_list(unit.member_positions)}
        if (employee.position or "").strip().lower() in positions:
            return 3
        if employee.department in set(load_json_list(unit.member_departments)):
            return 2
    roles = {str(r).strip().lower() for r in load_json_list(unit.member_roles)}
    if user is not None and (_role(user) or "").lower() in roles:
        return 1
    return 0


def _is_member(unit: OrgUnit, employee: Employee | None, user: User | None) -> bool:
    """Same membership rules the Org Chart page uses (org_chart.py)."""
    return _match_strength(unit, employee, user) > 0


def _home_unit(units: list, by_id: dict, employee: Employee | None, user: User | None):
    """The unit a person's requests start from. Deepest first; when they
    match several units at the same level (e.g. "Wingvan" by department
    and "Drivers" by role), the most specific rule wins -- named, then
    position, department, role -- so it isn't left to display order."""
    scored = [(u, _match_strength(u, employee, user)) for u in units]
    scored = [(u, strength) for u, strength in scored if strength > 0]
    if not scored:
        return None
    return sorted(
        scored,
        key=lambda pair: (-_depth(pair[0], by_id), -pair[1], pair[0].sort_order or 0, pair[0].id),
    )[0][0]


def _depth(unit: OrgUnit, by_id: dict) -> int:
    depth, seen, current = 0, set(), unit
    while current and current.parent_id and current.id not in seen:
        seen.add(current.id)
        current = by_id.get(current.parent_id)
        depth += 1
    return depth


def _deepest(units: list, by_id: dict):
    if not units:
        return None
    return sorted(units, key=lambda u: (-_depth(u, by_id), u.sort_order or 0, u.id))[0]


def _highest(units: list, by_id: dict):
    """Of the units someone heads, the one highest on the chart. Their own
    requests start above it: a person heading Mechanics (under Admins) and
    also Wingvan (under Coordinator) goes to Admins, not Coordinator."""
    if not units:
        return None
    return sorted(units, key=lambda u: (_depth(u, by_id), u.sort_order or 0, u.id))[0]


def resolve_chain(
    db: Session, employee: Employee | None, user: User | None, kind: str, units: list | None = None
) -> list[int]:
    """User ids who approve, in order, for this employee's request."""
    units = units if units is not None else db.query(OrgUnit).all()
    if not units:
        return []
    by_id = {u.id: u for u in units}
    user_id = user.id if user else None

    # A head sits one layer above the people they lead; heading several
    # units, their own requests go above the highest one.
    headed = [u for u in units if user_id and u.head_user_id == user_id]
    if headed:
        start_unit = _highest(headed, by_id)
        current = by_id.get(start_unit.parent_id) if start_unit.parent_id else None
    else:
        current = _home_unit(units, by_id, employee, user)

    chain: list[int] = []
    seen: set[int] = set()
    while current and current.id not in seen:
        seen.add(current.id)
        head = current.head_user_id
        if head and head != user_id and head not in chain and kind in unit_approves(current):
            chain.append(head)
        current = by_id.get(current.parent_id) if current.parent_id else None
    return chain


def immediate_head(db: Session, employee: Employee | None, user: User | None) -> int | None:
    """The first head above this person on the Org Chart, whatever that
    unit approves (e.g. who hears about a trip they cancelled)."""
    units = db.query(OrgUnit).all()
    if not units:
        return None
    by_id = {u.id: u for u in units}
    user_id = user.id if user else None
    headed = [u for u in units if user_id and u.head_user_id == user_id]
    if headed:
        start = _highest(headed, by_id)
        current = by_id.get(start.parent_id) if start.parent_id else None
    else:
        current = _home_unit(units, by_id, employee, user)
    seen: set[int] = set()
    while current and current.id not in seen:
        seen.add(current.id)
        if current.head_user_id and current.head_user_id != user_id:
            return current.head_user_id
        current = by_id.get(current.parent_id) if current.parent_id else None
    return None


def trips_for_me(db: Session, trips: list, user: User, kind: str) -> set[int]:
    """Ids of the trips waiting on this user at an approval step (kind =
    trip_coordinator / trip_office / trip_finance): the nearest head above
    the driver with that step ticked, or the next one up while they're out
    today. A driver with no such head isn't routed to anyone, so the trip
    counts for whoever can approve it."""
    units = db.query(OrgUnit).all()
    turn_by_driver: dict = {}
    mine = set()
    for trip in trips:
        if trip.driver_id not in turn_by_driver:
            driver = trip.driver
            chain = (
                resolve_chain(db, driver.employee, driver, kind, units) if driver else []
            )
            turn_by_driver[trip.driver_id] = (
                chain[effective_step(db, chain, 0)[0]] if chain else None
            )
        approver = turn_by_driver[trip.driver_id]
        if approver is None or approver == user.id:
            mine.add(trip.id)
    return mine


def my_approver_kinds(db: Session, user: User) -> dict:
    """Which types this user approves as an org chart head."""
    kinds = set()
    for unit in db.query(OrgUnit).filter(OrgUnit.head_user_id == user.id).all():
        kinds |= unit_approves(unit)
    return {k: k in kinds for k in APPROVAL_KINDS}


def dump_chain(chain: list[int]) -> str | None:
    return json.dumps(chain) if chain else None


def append_log(existing: str | None, user: User, action: str, remarks: str | None = None, **extra) -> str:
    log = load_json_list(existing)
    log.append(
        {
            "user_id": user.id,
            "name": display_name(user),
            "action": action,
            "remarks": remarks or None,
            "at": utc_to_ph(datetime.utcnow()).strftime("%Y-%m-%d %I:%M %p"),
            **extra,
        }
    )
    return json.dumps(log)


# =========================================================
# AWAY TODAY -- skip an approver who's absent / on leave
#
# While the approver whose turn it is is out today (attendance Absent or
# On Leave, or an approved leave covering today), the request moves to
# the next head up, who can approve straight away. The last approver is
# never skipped (there's no one above them).
# =========================================================
def _today_ph() -> date:
    return (datetime.utcnow() + timedelta(hours=8)).date()


def approver_away(db: Session, user_id: int, on_date: date | None = None) -> str | None:
    """"absent" / "on leave" when this approver is out that day, else None."""
    from app.models.attendance import AttendanceRecord
    from app.models.leave_request import LeaveRequest

    user = db.get(User, user_id)
    if not user or not user.employee_id:
        return None
    on_date = on_date or _today_ph()
    record = (
        db.query(AttendanceRecord.status)
        .filter(
            AttendanceRecord.employee_id == user.employee_id,
            AttendanceRecord.attendance_date == on_date,
        )
        .first()
    )
    if record and record[0] == "Absent":
        return "absent"
    if record and record[0] == "On Leave":
        return "on leave"
    leave = (
        db.query(LeaveRequest.id)
        .filter(
            LeaveRequest.employee_id == user.employee_id,
            LeaveRequest.status == "approved",
            LeaveRequest.start_date <= on_date,
            LeaveRequest.end_date >= on_date,
        )
        .first()
    )
    return "on leave" if leave else None


def effective_step(db: Session, chain: list[int], step: int | None) -> tuple[int, list]:
    """Whose turn it really is today: (index, [(skipped index, reason)])."""
    index = step or 0
    skipped = []
    while index < len(chain) - 1:
        reason = approver_away(db, chain[index])
        if not reason:
            break
        skipped.append((index, reason))
        index += 1
    return index, skipped


def acting_index(db: Session, chain: list[int], step: int | None, user_id: int):
    """Which step this user is approving as -- their own turn, or the turn
    passed to them because the approvers before them are out -- plus the
    skipped ones. None when it isn't their turn (e.g. a superadmin
    overriding)."""
    step = step or 0
    index, skipped = effective_step(db, chain, step)
    # Their own step, unless they're out today (then it's passed up and
    # they can't act on it -- see skipped_for()).
    if step < len(chain) and chain[step] == user_id and step == index:
        return step, []
    if index < len(chain) and chain[index] == user_id:
        return index, skipped
    return None, []


def skipped_for(db: Session, chain: list[int], step: int | None, user_id: int) -> str | None:
    """"absent" / "on leave" when this user's step was passed up because
    they're out today -- so they can see the request but not act on it."""
    _, skipped = effective_step(db, chain, step)
    for index, reason in skipped:
        if chain[index] == user_id:
            return reason
    return None


def log_skipped(db: Session, log_json: str | None, chain: list[int], skipped: list) -> str | None:
    """Adds a "skipped -- absent/on leave today" line per skipped approver."""
    for index, reason in skipped:
        user = db.get(User, chain[index])
        if user:
            log_json = append_log(log_json, user, "skipped", f"{reason} today")
    return log_json


def describe_chain(db: Session, chain_json: str | None, step: int | None, log_json: str | None, status_done: bool) -> dict:
    """Progress for the UI: every approver with approved / current /
    skipped (out today) / waiting, plus whose turn it really is."""
    chain = [int(i) for i in load_json_list(chain_json)]
    if not chain:
        return {"approval_steps": [], "approval_log": load_json_list(log_json)}
    users = {
        u.id: u
        for u in db.query(User).filter(User.id.in_(chain)).all()
    }
    step = step or 0
    current, skipped = (step, []) if status_done else effective_step(db, chain, step)
    skipped_reason = dict(skipped)
    name_of = lambda uid: display_name(users[uid]) if uid in users else f"User #{uid}"
    steps = []
    for index, uid in enumerate(chain):
        note = None
        if index < step:
            state = "approved"
        elif index in skipped_reason:
            state = "skipped"
            note = skipped_reason[index]
        elif index == current and not status_done:
            state = "current"
        elif status_done and index <= step:
            state = "done"
        else:
            state = "waiting"
        steps.append({"user_id": uid, "name": name_of(uid), "state": state, "note": note})
    away_note = None
    if skipped:
        away = ", ".join(f"{name_of(chain[i])} is {reason}" for i, reason in skipped)
        away_note = f"{away} today -- passed to {name_of(chain[current])}."
    return {
        "approval_steps": steps,
        "approval_step": step,
        "approval_total": len(chain),
        "approval_log": load_json_list(log_json),
        # Whose turn it really is today (after skipping anyone out).
        "current_approver_id": None if status_done else chain[current],
        "approver_away_note": away_note,
    }


# =========================================================
# TEAM SCOPE -- what an org chart head may see
#
# A head (any org unit with them as head_user_id) only sees the people
# in the units they head, plus every unit below those, plus themselves --
# on the Attendance list/grid and OT approvals. Superadmin and anyone who
# isn't a head see everyone, as before.
# =========================================================
def team_scope(db: Session, user: User | None) -> dict | None:
    """None = no limit. Otherwise {"employee_ids": set, "unit_names": [...]}."""
    if not user or (_role(user) or "").lower() == "superadmin":
        return None
    units = db.query(OrgUnit).all()
    headed = [u for u in units if u.head_user_id == user.id]
    if not headed:
        return None

    children: dict[int | None, list] = {}
    for unit in units:
        children.setdefault(unit.parent_id, []).append(unit)
    scope_units, stack, seen = [], list(headed), set()
    while stack:
        unit = stack.pop()
        if unit.id in seen:
            continue
        seen.add(unit.id)
        scope_units.append(unit)
        stack.extend(children.get(unit.id, []))

    employees = db.query(Employee).filter(Employee.is_active == 1).all()
    users_by_employee = {
        u.employee_id: u
        for u in db.query(User).filter(User.employee_id.isnot(None)).all()
    }
    ids = {
        emp.id
        for emp in employees
        if any(_is_member(unit, emp, users_by_employee.get(emp.id)) for unit in scope_units)
    }
    if user.employee_id:
        ids.add(user.employee_id)
    return {
        "employee_ids": ids,
        "unit_names": [u.name for u in headed],
    }


# =========================================================
# ALSO COVERS -- a head who also reviews other units' attendance
#
# Set per unit on the Org Chart (Edit Unit -> Also covers). "all" = every
# active office employee; a list = those units' people and heads (not the
# units under them). Trip-based people (drivers, helpers) are left out.
# Only counts while the unit has that approval type ticked.
# =========================================================
def load_covers(unit: OrgUnit) -> dict:
    try:
        value = json.loads(unit.also_covers) if unit.also_covers else {}
    except (TypeError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def covered_employee_ids(db: Session, user: User | None, kind: str = "attendance") -> set[int]:
    """People this user reviews through Also covers (empty if none)."""
    if not user:
        return set()
    from app.services.attendance_alerts import is_trip_based

    units = db.query(OrgUnit).all()
    settings = [
        load_covers(u).get(kind)
        for u in units
        if u.head_user_id == user.id and kind in unit_approves(u)
    ]
    settings = [s for s in settings if s]
    if not settings:
        return set()
    cover_all = any(s == "all" for s in settings)
    picked_ids = {
        int(i) for s in settings if isinstance(s, list) for i in s if str(i).isdigit()
    }
    picked = [u for u in units if u.id in picked_ids]
    head_ids = {u.head_user_id for u in picked if u.head_user_id}

    employees = db.query(Employee).filter(Employee.is_active == 1).all()
    users_by_employee = {
        u.employee_id: u
        for u in db.query(User).filter(User.employee_id.isnot(None)).all()
    }
    ids = set()
    for emp in employees:
        person = users_by_employee.get(emp.id)
        if is_trip_based(emp, person):
            continue
        if cover_all or (person and person.id in head_ids) or any(
            _is_member(u, emp, person) for u in picked
        ):
            ids.add(emp.id)
    return ids


def attendance_team_scope(db: Session, user: User | None) -> dict | None:
    """team_scope for attendance, plus the people from Also covers."""
    scope = team_scope(db, user)
    if scope is None:
        return None
    extra = covered_employee_ids(db, user, "attendance")
    if not extra:
        return scope
    return {
        "employee_ids": set(scope["employee_ids"]) | extra,
        "unit_names": scope["unit_names"],
        "covered_ids": extra - set(scope["employee_ids"]),
    }


def can_view_all_payroll(db: Session, user: User | None) -> bool:
    """Payroll needs everyone's attendance: superadmin, the payroll roles,
    or anyone granted the Payroll module."""
    if not user:
        return False
    if (_role(user) or "").lower() in ("superadmin", "admin", "payroll_admin"):
        return True
    if not user.employee_id:
        return False
    from app.models.employee_module_access import EmployeeModuleAccess

    return (
        db.query(EmployeeModuleAccess.id)
        .join(Employee, Employee.id == EmployeeModuleAccess.employee_id)
        .filter(
            Employee.id == user.employee_id,
            Employee.has_custom_module_access.is_(True),
            EmployeeModuleAccess.module_key == "payroll.payroll",
        )
        .first()
        is not None
    )
