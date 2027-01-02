"""Whose trips a person sees across Trip Management (Org Chart -> What they
can access -> Trip Management -> CDC / CPDC / Wing van). Stored on every one of their
"trip_management.*" grants (EmployeeModuleAccess.trip_groups; older rows
only have it on the Dashboard grant, which still counts).

  CDC ticked      = only CDC drivers / helpers and their trips
  CPDC ticked     = only CPDC drivers / helpers and their trips
  Wing van ticked = only wing van drivers and their trips
  all / none      = everyone (other drivers too, e.g. dump truck)

The ticks apply to whichever Trip Management pages the person has.

A group is a set of departments: CDC = CdcDriver + CdcHelper, CPDC =
CpdcDriver + CpdcHelper, WINGVAN = WingvanDriver. A trip counts when its
driver, or anyone riding as its helper, is in a ticked group's departments
-- except a wing van driver's trip, which is Wing van only: wing vans
borrow CDC / CPDC helpers, so the helper doesn't say whose trip it is.

Superadmin and people without custom access (role defaults) see everything
(None).

Adding a Trip Management page: filter its lists with scope_trips() /
scope_people(), check a picked driver with ensure_driver(), and put
dependencies=[Depends(guard_trip_scope)] on its router so a trip can't be
opened or changed by its id either.
"""

import json

from fastapi import Depends, HTTPException, Request
from sqlalchemy import and_, exists, func, or_, select
from sqlalchemy.orm import Session

from app.core.database import get_db
from app.core.dependencies import get_current_user
from app.models.employee_module_access import EmployeeModuleAccess
from app.models.employees import Employee
from app.models.trip_helper import TripHelper
from app.models.trips import Trip
from app.models.user import User

TRIP_MODULE_PREFIX = "trip_management."

# group -> its departments
TRIP_GROUPS = {
    "CDC": ("CdcDriver", "CdcHelper"),
    "CPDC": ("CpdcDriver", "CpdcHelper"),
    "WINGVAN": ("WingvanDriver",),
}
GROUP_LABELS = {"WINGVAN": "Wing van"}
WINGVAN = "WINGVAN"
# Wing vans have no helpers of their own: they pick from these.
SHARED_HELPERS = ("cdchelper", "cpdchelper")


def load_trip_groups(value) -> list[str]:
    try:
        groups = json.loads(value or "[]")
    except ValueError:
        return []
    return [g for g in (groups if isinstance(groups, list) else []) if g in TRIP_GROUPS]


def saved_trip_groups(db: Session, employee_id: int) -> list[str]:
    """What's ticked for this person, from any Trip Management grant."""
    groups: set[str] = set()
    for (value,) in db.query(EmployeeModuleAccess.trip_groups).filter(
        EmployeeModuleAccess.employee_id == employee_id,
        EmployeeModuleAccess.module_key.like(f"{TRIP_MODULE_PREFIX}%"),
        EmployeeModuleAccess.trip_groups.isnot(None),
    ):
        groups.update(load_trip_groups(value))
    return sorted(groups)


def allowed_trip_groups(db: Session, user: User | None) -> set[str] | None:
    """The groups (CDC / CPDC / WINGVAN) this person is limited to, or None (all)."""
    if user is None or not user.employee_id:
        return None
    role = user.role.value if hasattr(user.role, "value") else user.role
    if role == "superadmin":
        return None
    custom = (
        db.query(Employee.id)
        .filter(Employee.id == user.employee_id, Employee.has_custom_module_access.is_(True))
        .first()
    )
    groups = set(saved_trip_groups(db, user.employee_id)) if custom else set()
    # All ticked = everyone, the same as none.
    return None if not groups or groups == set(TRIP_GROUPS) else groups


def pick_trip_group(allowed: set[str] | None, picked: str | None) -> set[str] | None:
    """The dashboard's CDC / CPDC filter on top of the person's own limit:
    a group they may see narrows to just that group; anything else (blank,
    unknown, or a group outside their limit) leaves their limit as is."""
    picked = (picked or "").strip().upper()
    if picked not in TRIP_GROUPS or (allowed is not None and picked not in allowed):
        return allowed
    return {picked}


def visible_trip_groups(allowed: set[str] | None) -> list[str]:
    """The groups this person can filter between (all when unlimited)."""
    return [g for g in TRIP_GROUPS if allowed is None or g in allowed]


def group_departments(allowed: set[str]) -> set[str]:
    """The departments (lowercase) of these groups, drivers' and helpers'."""
    return {d.lower() for g in allowed if g in TRIP_GROUPS for d in TRIP_GROUPS[g]}


# ---------------------------------------------------------------- people


def in_groups(employee, allowed: set[str] | None) -> bool:
    """This employee belongs to the allowed groups (always, when None)."""
    if allowed is None:
        return True
    department = (getattr(employee, "department", None) or "").strip().lower()
    return department in group_departments(allowed)


def can_pick_helper(employee, allowed: set[str] | None) -> bool:
    """Who they may put on a trip as helper: their groups' people, and for
    wing van also the CDC / CPDC helpers wing vans borrow."""
    if in_groups(employee, allowed):
        return True
    department = (getattr(employee, "department", None) or "").strip().lower()
    return WINGVAN in allowed and department in SHARED_HELPERS


def scope_people(query, allowed: set[str] | None):
    """Only employees of the allowed groups, on a query that has Employee."""
    if allowed is None:
        return query
    return query.filter(func.lower(Employee.department).in_(group_departments(allowed)))


def groups_label(allowed: set[str]) -> str:
    return " / ".join(GROUP_LABELS.get(g, g) for g in sorted(allowed))


def ensure_employee(db: Session, user: User, employee_id: int | None) -> None:
    allowed = allowed_trip_groups(db, user)
    if allowed is None:
        return
    employee = db.get(Employee, employee_id) if employee_id else None
    if not in_groups(employee, allowed):
        raise HTTPException(
            status_code=403,
            detail=f"You can only work with {groups_label(allowed)} drivers and helpers.",
        )


def ensure_driver(db: Session, user: User, driver: User) -> None:
    """A driver picked for a trip has to be in the person's groups."""
    ensure_employee(db, user, driver.employee_id)


# ----------------------------------------------------------------- trips


def scope_trips(query, allowed: set[str] | None):
    """Only trips of the allowed groups (no limit when None): by the driver
    or a helper, but a wing van driver's trip only by the driver."""
    if allowed is None:
        return query
    departments = group_departments(allowed)
    if not departments:
        return query.filter(Trip.id == 0)
    people = select(Employee.id).where(func.lower(Employee.department).in_(departments))
    drivers = select(User.id).where(User.employee_id.in_(people))
    has_helper = exists().where(TripHelper.trip_id == Trip.id, TripHelper.helper_id.in_(people))
    wing_drivers = (
        select(User.id)
        .join(Employee, Employee.id == User.employee_id)
        .where(func.lower(Employee.department).in_(group_departments({WINGVAN})))
    )
    return query.filter(
        or_(
            Trip.driver_id.in_(drivers),
            and_(has_helper, Trip.driver_id.notin_(wing_drivers)),
        )
    )


def visible_trip_ids(db: Session, trip_ids, allowed: set[str] | None) -> set[int]:
    """Which of these trips the person may see."""
    ids = {int(i) for i in trip_ids if i}
    if allowed is None or not ids:
        return ids
    return {i for (i,) in scope_trips(db.query(Trip.id).filter(Trip.id.in_(ids)), allowed)}


def ensure_trip(db: Session, user: User, trip_id: int | None) -> None:
    """403 when this trip isn't one of the person's CDC / CPDC trips."""
    allowed = allowed_trip_groups(db, user)
    if allowed is None or not trip_id:
        return
    if int(trip_id) not in visible_trip_ids(db, [trip_id], allowed):
        raise HTTPException(
            status_code=403,
            detail=f"You can only view {groups_label(allowed)} trips.",
        )


def _trip_of(db: Session, params: dict) -> int | None:
    """The trip a URL is about: its trip_id, or its photo's / charge's trip."""

    def number(name):
        try:
            return int(params.get(name) or 0)
        except (TypeError, ValueError):
            return 0

    if number("trip_id"):
        return number("trip_id")
    if number("file_id"):
        from app.models.files import File
        from app.models.trip_stops import TripStop

        row = db.get(File, number("file_id"))
        if row and row.entity_type == "trip":
            return row.entity_id
        if row and row.entity_type == "trip_stop":
            return db.query(TripStop.trip_id).filter(TripStop.id == row.entity_id).scalar()
    if number("charge_id"):
        from app.models.trip_charge import TripCharge

        return db.query(TripCharge.trip_id).filter(TripCharge.id == number("charge_id")).scalar()
    return None


def guard_trip_scope(
    request: Request,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
) -> None:
    """Router dependency: every URL with a trip_id, file_id or charge_id is
    checked against the person's CDC / CPDC limit."""
    if allowed_trip_groups(db, user) is not None:
        ensure_trip(db, user, _trip_of(db, request.path_params))
