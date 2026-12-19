"""HR approvals: new hires (applicant -> employee) and Work History changes
wait for the HR approver before they count.

- Approver = the Org Chart tick HRIS -> Employees -> "Approve new hires and
  Work History changes" (HR_APPROVE), or a superadmin. Given per person,
  never by role (role_defaults.PER_PERSON_KEYS).
- Rates: the approver sees and fills the rate, except for the Admin
  department, whose rates only a superadmin sees or fills. Everyone else
  (HR encoders) never sees rates; they can only flag "pay change" so the
  approver fills it.
- A change entered by an approver applies straight away (they are the
  approval). One entered by anyone else is PENDING until approved.

Endpoints: app/api/hr_approvals.py (queue, bell, approve / reject),
app/api/employees.py (Work History), app/api/admin/applicants.py (Send for
approval / Convert).
"""

from fastapi import HTTPException
from sqlalchemy.orm import Session

HR_APPROVE = "hris.hr_approve"
ADMIN_DEPARTMENT = "admin"


def _role(user) -> str:
    return (getattr(user.role, "value", user.role) or "") if user else ""


def is_superadmin(user) -> bool:
    return _role(user) == "superadmin"


def is_admin_department(department: str | None) -> bool:
    return (department or "").strip().lower() == ADMIN_DEPARTMENT


def is_approver(db: Session, user) -> bool:
    if not user:
        return False
    from app.core.dependencies import has_editable_grant

    return has_editable_grant(db, user, [HR_APPROVE])


def can_set_rate(db: Session, user, *departments: str | None) -> bool:
    """Sees and fills the rate for an employee in these department(s) --
    a move into or out of Admin counts as Admin."""
    if is_superadmin(user):
        return True
    if any(is_admin_department(d) for d in departments):
        return False
    return is_approver(db, user)


def can_approve(db: Session, user, *departments: str | None, pay: bool = False) -> bool:
    """Approves a change / new hire. One that needs an Admin department rate
    (a new Admin hire, or an Admin pay change) is superadmin-only."""
    if is_superadmin(user):
        return True
    if not is_approver(db, user):
        return False
    if pay and any(is_admin_department(d) for d in departments):
        return False
    return True


def ensure_can_approve(db: Session, user, *departments: str | None, pay: bool = False):
    if can_approve(db, user, *departments, pay=pay):
        return
    if is_approver(db, user):
        raise HTTPException(
            status_code=403,
            detail="Admin department rates are set by a superadmin -- a superadmin approves this one.",
        )
    raise HTTPException(
        status_code=403,
        detail=(
            "You need HRIS -> Employees -> Approve new hires and Work History changes "
            "on the Org Chart to do this."
        ),
    )


def anyone_else_approves(db: Session) -> bool:
    """Someone other than superadmins holds the tick -- then superadmins only
    get bell alerts for what needs a superadmin (Admin department rates)."""
    from app.models.employee_module_access import EmployeeModuleAccess
    from app.models.employees import Employee

    return (
        db.query(EmployeeModuleAccess.id)
        .join(Employee, Employee.id == EmployeeModuleAccess.employee_id)
        .filter(
            Employee.is_active == 1,
            Employee.has_custom_module_access.is_(True),
            EmployeeModuleAccess.module_key == HR_APPROVE,
            EmployeeModuleAccess.can_edit.is_(True),
        )
        .first()
        is not None
    )


def waits_on(db: Session, user, *departments: str | None, pay: bool = False, others: bool | None = None) -> bool:
    """For the bell: does this item wait on this user? A superadmin gets it
    when it needs a superadmin, or when no one else holds the tick."""
    if is_superadmin(user):
        needs_superadmin = pay and any(is_admin_department(d) for d in departments)
        if needs_superadmin:
            return True
        return not (anyone_else_approves(db) if others is None else others)
    return can_approve(db, user, *departments, pay=pay)
