"""Inactive employees could still log in: their user accounts stayed
active. From now on setting an employee inactive deactivates their account
(app/services/user_service.sync_users_with_employee); this turns off the
accounts of employees who are already inactive, logged in each user's
revisions.

Revision ID: y1b2c3d4e5f7
Revises: x0a1b2c3d4e6
"""

from datetime import datetime

import sqlalchemy as sa
from alembic import op

revision = "y1b2c3d4e5f7"
down_revision = "x0a1b2c3d4e6"
branch_labels = None
depends_on = None

REASON = "Employee is inactive (account turned off when inactive employees were blocked from logging in)."


def upgrade():
    bind = op.get_bind()
    rows = bind.execute(
        sa.text(
            "SELECT u.id FROM tpc_users u JOIN tpc_employees e ON e.id = u.employee_id "
            "WHERE e.is_active = 0 AND u.is_active = :yes"
        ),
        {"yes": True},
    ).fetchall()
    ids = [r[0] for r in rows]
    if not ids:
        return
    now = datetime.utcnow()
    for user_id in ids:
        bind.execute(
            sa.text(
                "INSERT INTO tpc_user_revisions (user_id, field_changed, old_value, new_value, reason, created_at) "
                "VALUES (:uid, 'is_active', 'True', 'False', :reason, :now)"
            ),
            {"uid": user_id, "reason": REASON, "now": now},
        )
        bind.execute(
            sa.text("UPDATE tpc_users SET is_active = :no WHERE id = :uid"),
            {"no": False, "uid": user_id},
        )


def downgrade():
    # Not reversed: turning these accounts back on would let inactive
    # employees log in again.
    pass
