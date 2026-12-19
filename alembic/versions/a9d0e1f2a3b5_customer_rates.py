"""Customer rates: a trip rate rule can belong to a customer (Customer
Chart -> customer -> Rates), beating lane and category rates for that
customer's trips. The rule history keeps the customer too.

Revision ID: a9d0e1f2a3b5
Revises: f8c9d0e1f2a4
"""

import sqlalchemy as sa
from alembic import op

revision = "a9d0e1f2a3b5"
down_revision = "f8c9d0e1f2a4"
branch_labels = None
depends_on = None

FK = "fk_tpc_trip_rate_rules_customer_id"


def upgrade():
    op.add_column("tpc_trip_rate_rules", sa.Column("customer_id", sa.Integer(), nullable=True))
    op.create_index("ix_tpc_trip_rate_rules_customer_id", "tpc_trip_rate_rules", ["customer_id"])
    op.create_foreign_key(FK, "tpc_trip_rate_rules", "tpc_customers", ["customer_id"], ["id"])
    op.add_column("tpc_trip_rate_rule_history", sa.Column("customer_id", sa.Integer(), nullable=True))
    op.create_index(
        "ix_tpc_trip_rate_rule_history_customer_id", "tpc_trip_rate_rule_history", ["customer_id"]
    )


def downgrade():
    op.drop_index("ix_tpc_trip_rate_rule_history_customer_id", "tpc_trip_rate_rule_history")
    op.drop_column("tpc_trip_rate_rule_history", "customer_id")
    op.drop_constraint(FK, "tpc_trip_rate_rules", type_="foreignkey")
    op.drop_index("ix_tpc_trip_rate_rules_customer_id", "tpc_trip_rate_rules")
    op.drop_column("tpc_trip_rate_rules", "customer_id")
