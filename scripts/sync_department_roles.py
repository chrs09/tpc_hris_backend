"""
Login roles that don't match the employee's department.

Before Dec 19, 2026 moving someone in 201 -> Work History (e.g. CdcHelper
-> CdcDriver) changed the department but not the login role on Users.
Changes now update it (app/services/job_history.sync_user_role); this
fixes the accounts left behind.

    python -m scripts.sync_department_roles            # list only
    python -m scripts.sync_department_roles --apply    # fix them

Only Driver / Helper / Employee accounts change (CdcDriver / CpdcDriver /
WingvanDriver -> Driver, CdcHelper / CpdcHelper -> Helper, any other ->
Employee). Office roles (superadmin, admin, coordinators, payroll,
office) are left alone.
"""

import argparse

import app.models  # noqa: F401  (register every model before querying)

from app.core.database import SessionLocal
from app.models.employees import Employee
from app.models.user import User
from app.services.job_history import _DEPARTMENT_ROLES
from app.services.user_roles import role_for_department


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--apply", action="store_true", help="save the fixes")
    args = parser.parse_args()

    db = SessionLocal()
    try:
        rows = (
            db.query(User, Employee)
            .join(Employee, Employee.id == User.employee_id)
            .order_by(Employee.last_name, Employee.first_name)
            .all()
        )
        changed = 0
        for user, emp in rows:
            role = getattr(user.role, "value", user.role)
            wanted = role_for_department(emp.department)
            if role not in _DEPARTMENT_ROLES or role == wanted.value:
                continue
            changed += 1
            name = f"{emp.first_name} {emp.last_name}".strip()
            print(f"{name:30} {user.username:20} {emp.department or '-':14} {role} -> {wanted.value}")
            user.role = wanted
        if not changed:
            print("All login roles match their department.")
        elif args.apply:
            db.commit()
            print(f"\nFixed {changed} account(s).")
        else:
            db.rollback()
            print(f"\n{changed} account(s) to fix. Run again with --apply to save.")
    finally:
        db.close()


if __name__ == "__main__":
    main()
