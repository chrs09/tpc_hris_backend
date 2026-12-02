"""Customer Chart: a location can also be in other tiers

Revision ID: n0c1d2e3f4a6
Revises: m9b0c1d2e3f5
Create Date: 2026-12-03
"""

import sqlalchemy as sa
from alembic import op

revision = "n0c1d2e3f4a6"
down_revision = "m9b0c1d2e3f5"
branch_labels = None
depends_on = None

T = "tpc_store_customer_tiers"


def upgrade():
    op.create_table(
        T,
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column(
            "store_id", sa.Integer(), sa.ForeignKey("tpc_stores.id", ondelete="CASCADE"), nullable=False
        ),
        sa.Column(
            "customer_tier_id",
            sa.Integer(),
            sa.ForeignKey("tpc_customer_tiers.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.UniqueConstraint("store_id", "customer_tier_id", name="uq_store_customer_tier"),
    )
    op.create_index("ix_tpc_store_customer_tiers_id", T, ["id"])
    op.create_index("ix_tpc_store_customer_tiers_store_id", T, ["store_id"])
    op.create_index("ix_tpc_store_customer_tiers_customer_tier_id", T, ["customer_tier_id"])


def downgrade():
    op.drop_index("ix_tpc_store_customer_tiers_customer_tier_id", table_name=T)
    op.drop_index("ix_tpc_store_customer_tiers_store_id", table_name=T)
    op.drop_index("ix_tpc_store_customer_tiers_id", table_name=T)
    op.drop_table(T)
