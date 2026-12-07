"""Log of reveals of full bank / ID numbers (Administrator -> Confidential
Views; app/services/confidential.py).

Revision ID: w9f0a1b2c3d5
Revises: v8e9f0a1b2c4
"""

import sqlalchemy as sa
from alembic import op

revision = "w9f0a1b2c3d5"
down_revision = "v8e9f0a1b2c4"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "tpc_confidential_views",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("viewed_at", sa.DateTime(), nullable=False),
        sa.Column("user_id", sa.Integer(), nullable=True),
        sa.Column("user_name", sa.String(150), nullable=True),
        sa.Column("subject_type", sa.String(20), nullable=False),
        sa.Column("subject_id", sa.Integer(), nullable=False),
        sa.Column("subject_name", sa.String(200), nullable=True),
        sa.Column("what", sa.String(30), nullable=False),
        sa.Column("source", sa.String(60), nullable=True),
    )
    op.create_index("ix_tpc_confidential_views_id", "tpc_confidential_views", ["id"])
    op.create_index("ix_tpc_confidential_views_viewed_at", "tpc_confidential_views", ["viewed_at"])
    op.create_index("ix_tpc_confidential_views_user_id", "tpc_confidential_views", ["user_id"])
    op.create_index("ix_tpc_confidential_views_subject_id", "tpc_confidential_views", ["subject_id"])


def downgrade():
    op.drop_table("tpc_confidential_views")
