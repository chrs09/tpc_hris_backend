"""Closing period: log of closes and reopens (Finance -> Closing Period).

Revision ID: n2f3a4b5c6d8
Revises: m1e2f3a4b5c7
"""

import sqlalchemy as sa
from alembic import op

revision = "n2f3a4b5c6d8"
down_revision = "m1e2f3a4b5c7"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "tpc_closing_logs",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("action", sa.String(10), nullable=False),
        sa.Column("closed_before", sa.Date(), nullable=True),
        sa.Column("closed_through", sa.Date(), nullable=False),
        sa.Column("note", sa.Text(), nullable=True),
        sa.Column("open_items", sa.Text(), nullable=True),
        sa.Column("user_id", sa.Integer(), sa.ForeignKey("tpc_users.id"), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
    )


def downgrade():
    op.drop_table("tpc_closing_logs")
