"""Whose trips a person sees on the Trip Dashboard (Org Chart -> What they
can access -> Trip Management -> Dashboard -> CDC / CPDC). Stored on their
"trip_management.trip_dashboard" grant (EmployeeModuleAccess.trip_groups);
none ticked = every trip.

A group is a pair of departments: CDC = CdcDriver + CdcHelper, CPDC =
CpdcDriver + CpdcHelper. A trip counts when its driver, or any of its
helpers, is in a ticked group's department.

Superadmin, people without custom access (role defaults) and grants with
no group ticked see everything (None).
"""

import json

from sqlalchemy import exists, func, or_, select
from sqlalchemy.orm import Session

from app.models.employee_module_access import EmployeeModuleAccess
from app.models.employees import Employee
from app.models.trip_helper import TripHelper
from app.models.trips import Trip
from app.models.user import User

DASHBOARD_MODULE = "trip_management.trip_dashboard"

# group -> (drivers' department, helpers' department)
TRIP_GROUPS = {
    "CDC": ("CdcDriver", "CdcHelper"),
    "CPDC": ("CpdcDriver", "CpdcHelper"),
}


def load_trip_groups(value) -> list[str]:
    try:
        groups = json.loads(value or "[]")
    except ValueError:
        return []
    return [g for g in (groups if isinstance(groups, list) else []) if g in TRIP_GROUPS]


def allowed_trip_groups(db: Session, user: User | None) -> set[str] | None:
    """The groups (CDC / CPDC) this person is limited to, or None (all)."""
    if user is None or not user.employee_id:
        return None
    role = user.role.value if hasattr(user.role, "value") else user.role
    if role == "superadmin":
        return None
    row = (
        db.query(EmployeeModuleAccess.trip_groups)
        .join(Employee, Employee.id == EmployeeModuleAccess.employee_id)
        .filter(
            Employee.id == user.employee_id,
            Employee.has_custom_module_access.is_(True),
            EmployeeModuleAccess.module_key == DASHBOARD_MODULE,
        )
        .first()
    )
    groups = load_trip_groups(row[0]) if row else []
    return set(groups) or None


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


def scope_trips(query, allowed: set[str] | None):
    """Only trips whose driver or a helper is in the allowed groups' departments
    (no limit when None)."""
    if allowed is None:
        return query
    driver_depts = [TRIP_GROUPS[g][0].lower() for g in allowed if g in TRIP_GROUPS]
    helper_depts = [TRIP_GROUPS[g][1].lower() for g in allowed if g in TRIP_GROUPS]
    if not driver_depts:
        return query.filter(Trip.id == 0)
    drivers = (
        select(User.id)
        .join(Employee, Employee.id == User.employee_id)
        .where(func.lower(Employee.department).in_(driver_depts))
    )
    helpers = select(Employee.id).where(func.lower(Employee.department).in_(helper_depts))
    has_helper = exists().where(TripHelper.trip_id == Trip.id, TripHelper.helper_id.in_(helpers))
    return query.filter(or_(Trip.driver_id.in_(drivers), has_helper))
