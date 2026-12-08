"""Which hubs' trips a person sees on the Trip Dashboard (Org Chart -> What
they can access -> Trip Management -> Dashboard -> hubs). Stored on their
"trip_management.trip_dashboard" grant (EmployeeModuleAccess.hub_ids);
empty = every hub.

Superadmin, people without custom access (role defaults) and grants with
no hubs picked see everything (None). Otherwise only trips whose start
point (Trip.origin_store_id, a Store with is_hub) is one of those hubs.
"""

import json

from sqlalchemy.orm import Session

from app.models.employee_module_access import EmployeeModuleAccess
from app.models.employees import Employee
from app.models.trips import Trip
from app.models.user import User

DASHBOARD_MODULE = "trip_management.trip_dashboard"


def load_hub_ids(value) -> list[int]:
    try:
        ids = json.loads(value or "[]")
    except ValueError:
        return []
    out = []
    for i in ids if isinstance(ids, list) else []:
        try:
            out.append(int(i))
        except (TypeError, ValueError):
            continue
    return out


def allowed_hub_ids(db: Session, user: User | None) -> set[int] | None:
    """The hub (store) ids this person is limited to, or None (all)."""
    if user is None or not user.employee_id:
        return None
    role = user.role.value if hasattr(user.role, "value") else user.role
    if role == "superadmin":
        return None
    row = (
        db.query(EmployeeModuleAccess.hub_ids)
        .join(Employee, Employee.id == EmployeeModuleAccess.employee_id)
        .filter(
            Employee.id == user.employee_id,
            Employee.has_custom_module_access.is_(True),
            EmployeeModuleAccess.module_key == DASHBOARD_MODULE,
        )
        .first()
    )
    ids = load_hub_ids(row[0]) if row else []
    return set(ids) or None


def scope_trips(query, allowed: set[int] | None):
    """Only trips from the allowed hubs (no limit when None)."""
    if allowed is None:
        return query
    return query.filter(Trip.origin_store_id.in_(allowed or {0}))
