"""minimum wages by effective date

Revision ID: k9c0d1e2f3a5
Revises: j8b9c0d1e2f4
"""

from datetime import date, datetime

import sqlalchemy as sa
from alembic import op

revision = "k9c0d1e2f3a5"
down_revision = "j8b9c0d1e2f4"
branch_labels = None
depends_on = None


def upgrade():
    table = op.create_table(
        "tpc_minimum_wages",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("effective_date", sa.Date(), nullable=False),
        sa.Column("daily_wage", sa.Numeric(10, 2), nullable=False),
        sa.Column("area", sa.String(100), nullable=True),
        sa.Column("note", sa.String(255), nullable=True),
        sa.Column("created_by_user_id", sa.Integer(), nullable=True),
        sa.Column("updated_by_user_id", sa.Integer(), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
    )
    op.create_index("ix_tpc_minimum_wages_effective_date", "tpc_minimum_wages", ["effective_date"], unique=True)
    now = datetime.utcnow()
    # The dated rows of the payroll team's PhilHealth sheet (Class A Cities).
    op.bulk_insert(
        table,
        [
            {"effective_date": d, "daily_wage": w, "area": "Class A Cities", "note": None,
             "created_at": now, "updated_at": now}
            for d, w in ((date(2024, 10, 2), 501), (date(2025, 10, 4), 540), (date(2026, 10, 14), 582))
        ],
    )


def downgrade():
    op.drop_index("ix_tpc_minimum_wages_effective_date", table_name="tpc_minimum_wages")
    op.drop_table("tpc_minimum_wages")
