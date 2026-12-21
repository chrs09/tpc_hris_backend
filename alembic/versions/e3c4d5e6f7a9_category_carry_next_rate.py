"""Trip category: succeeding trips that day pay this category's next rate

Revision ID: e3c4d5e6f7a9
Revises: d2b3c4d5e6f8
"""

import sqlalchemy as sa
from alembic import op

revision = "e3c4d5e6f7a9"
down_revision = "d2b3c4d5e6f8"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column(
        "tpc_trip_rate_profiles",
        sa.Column("carry_next_rate", sa.Boolean(), nullable=False, server_default=sa.false()),
    )


def downgrade():
    op.drop_column("tpc_trip_rate_profiles", "carry_next_rate")
