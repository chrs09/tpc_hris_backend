"""Encrypt bank account numbers / names and SSS, PhilHealth, Pag-IBIG, TIN
(employees, applicants, ID number change history). Columns widen to fit
the ciphertext, then every saved value is encrypted with
FIELD_ENCRYPTION_KEY (app/core/field_crypto.py).

Needs FIELD_ENCRYPTION_KEY in .env before running; stops with a message
otherwise. Back the key up first: without it the numbers can't be read.

Downgrade decrypts back to plain text (needs the same key).

Revision ID: v8e9f0a1b2c4
Revises: u7d8e9f0a1b3
"""

import sqlalchemy as sa
from alembic import op

from app.core.field_crypto import ENCRYPTED_LENGTH, decrypt, encrypt, fernet

revision = "v8e9f0a1b2c4"
down_revision = "u7d8e9f0a1b3"
branch_labels = None
depends_on = None

# table: {column: original length}
COLUMNS = {
    "tpc_employee_bank": {"account_name": 150, "account_number": 100},
    "tpc_employee_government_details": {
        "sss_number": 50, "philhealth_number": 50, "pagibig_number": 50, "tin_number": 50,
    },
    "tpc_applicant_onboarding": {
        "sss": 50, "philhealth": 50, "pagibig": 50, "tin": 50,
        "account_name": 150, "account_number": 100,
    },
    "tpc_gov_number_changes": {"old_value": 50, "new_value": 50},
}
CHUNK = 500


def _convert(conn, table: str, columns: list[str], convert) -> None:
    last = 0
    select = sa.text(
        f"SELECT id, {', '.join(columns)} FROM {table} WHERE id > :last ORDER BY id LIMIT :n"
    )
    update = sa.text(
        f"UPDATE {table} SET {', '.join(f'{c} = :{c}' for c in columns)} WHERE id = :id"
    )
    while True:
        rows = conn.execute(select, {"last": last, "n": CHUNK}).fetchall()
        if not rows:
            break
        for row in rows:
            last = row[0]
            values = dict(zip(columns, row[1:]))
            new = {c: convert(v) for c, v in values.items()}
            if new != values:
                conn.execute(update, {**new, "id": row[0]})


def upgrade():
    fernet()  # stops here with a clear message when the key isn't set
    conn = op.get_bind()
    for table, columns in COLUMNS.items():
        with op.batch_alter_table(table) as batch:
            for column, length in columns.items():
                batch.alter_column(
                    column,
                    existing_type=sa.String(length),
                    type_=sa.String(ENCRYPTED_LENGTH),
                    existing_nullable=True,
                )
        _convert(conn, table, list(columns), encrypt)


def downgrade():
    fernet()
    conn = op.get_bind()
    for table, columns in COLUMNS.items():
        _convert(conn, table, list(columns), decrypt)
        with op.batch_alter_table(table) as batch:
            for column, length in columns.items():
                batch.alter_column(
                    column,
                    existing_type=sa.String(ENCRYPTED_LENGTH),
                    type_=sa.String(max(length, 255)),
                    existing_nullable=True,
                )
