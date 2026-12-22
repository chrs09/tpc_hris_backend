"""Loan Amortization access moves from Finance to HRIS

Renames the module key finance.loan_amortization -> hris.loan_amortization
on employees' grants and on role defaults, so everyone keeps their access.

Revision ID: i7a8b9c0d1e3
Revises: h6f7a8b9c0d2
"""

from alembic import op

revision = "i7a8b9c0d1e3"
down_revision = "h6f7a8b9c0d2"
branch_labels = None
depends_on = None

OLD, NEW = "finance.loan_amortization", "hris.loan_amortization"


def _move(old, new):
    op.execute(f"UPDATE tpc_employee_module_access SET module_key = '{new}' WHERE module_key = '{old}'")
    op.execute(
        f"UPDATE tpc_role_module_defaults SET module_keys = REPLACE(module_keys, '\"{old}\"', '\"{new}\"') "
        f"WHERE module_keys LIKE '%{old}%'"
    )


def upgrade():
    _move(OLD, NEW)


def downgrade():
    _move(NEW, OLD)
