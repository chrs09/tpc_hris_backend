"""Cache versions: shared invalidation counter for the result cache
(app/core/cache.py) across server processes

Revision ID: q3f4a5b6c7d9
Revises: p2e3f4a5b6c8
Create Date: 2026-12-04
"""

import sqlalchemy as sa
from alembic import op

revision = "q3f4a5b6c7d9"
down_revision = "p2e3f4a5b6c8"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "tpc_cache_versions",
        sa.Column("name", sa.String(50), primary_key=True),
        sa.Column("version", sa.BigInteger(), nullable=False, server_default="0"),
    )


def downgrade():
    op.drop_table("tpc_cache_versions")
