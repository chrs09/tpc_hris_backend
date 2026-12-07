"""Hide confidential data already saved:
- applicant onboarding links: keep only the hash of each token (links
  already sent still work, see hash_link_token);
- System Logs and Error Logs: hide bank / ID numbers, pay and personal
  details in the rows written before redaction (app/services/redaction.py),
  and the onboarding token in logged URLs.

Data only, no schema change. Downgrade does nothing: hidden values can't
be brought back.

Revision ID: u7d8e9f0a1b3
Revises: t6c7d8e9f0a2
"""

import ast
import hashlib
import json
import re

import sqlalchemy as sa
from alembic import op

from app.services.redaction import (
    MASK,
    is_sensitive,
    mask_path,
    redact,
    redact_validation_errors,
    strip_sql_parameters,
)

revision = "u7d8e9f0a1b3"
down_revision = "t6c7d8e9f0a2"
branch_labels = None
depends_on = None

CHUNK = 500
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")


def _hash_onboarding_tokens(conn):
    rows = conn.execute(
        sa.text("SELECT id, onboarding_token FROM tpc_applicants WHERE onboarding_token IS NOT NULL")
    ).fetchall()
    for row_id, token in rows:
        if _SHA256_RE.match(token):
            continue  # already hashed
        conn.execute(
            sa.text("UPDATE tpc_applicants SET onboarding_token = :t WHERE id = :id"),
            {"t": hashlib.sha256(token.encode("utf-8")).hexdigest(), "id": row_id},
        )


def _clean_body(body):
    if not body:
        return body
    try:
        data = json.loads(body)
    except ValueError:
        # Cut short when it was logged, so it can't be read safely.
        return json.dumps({"_note": "hidden (confidential data review)"})
    return json.dumps(redact(data), ensure_ascii=False, default=str)


def _clean_changes(text):
    if not text:
        return text
    try:
        changes = json.loads(text)
    except ValueError:
        return None
    for change in changes if isinstance(changes, list) else []:
        table = change.get("table")
        fields = change.get("fields") or {}
        for key in list(fields):
            if is_sensitive(key, table):
                fields[key] = [None if change.get("action") == "created" else MASK, MASK]
    return json.dumps(changes, ensure_ascii=False, default=str)


def _clean_activity_logs(conn):
    last = 0
    while True:
        rows = conn.execute(
            sa.text(
                "SELECT id, path, body, changes FROM tpc_activity_logs "
                "WHERE id > :last ORDER BY id LIMIT :n"
            ),
            {"last": last, "n": CHUNK},
        ).fetchall()
        if not rows:
            break
        for row_id, path, body, changes in rows:
            last = row_id
            new = (mask_path(path), _clean_body(body), _clean_changes(changes))
            if new != (path, body, changes):
                conn.execute(
                    sa.text(
                        "UPDATE tpc_activity_logs SET path = :p, body = :b, changes = :c WHERE id = :id"
                    ),
                    {"p": new[0], "b": new[1], "c": new[2], "id": row_id},
                )


def _clean_detail(detail, status_code):
    if not detail:
        return detail
    if status_code == 422:
        try:
            errors = ast.literal_eval(detail)
        except (ValueError, SyntaxError):
            return "hidden (confidential data review)"
        return str(redact_validation_errors(errors))
    return strip_sql_parameters(detail)


def _clean_error_logs(conn):
    last = 0
    while True:
        rows = conn.execute(
            sa.text(
                "SELECT id, url, status_code, detail, traceback FROM tpc_error_logs "
                "WHERE id > :last ORDER BY id LIMIT :n"
            ),
            {"last": last, "n": CHUNK},
        ).fetchall()
        if not rows:
            break
        for row_id, url, status_code, detail, tb in rows:
            last = row_id
            new = (mask_path(url), _clean_detail(detail, status_code), strip_sql_parameters(tb))
            if new != (url, detail, tb):
                conn.execute(
                    sa.text(
                        "UPDATE tpc_error_logs SET url = :u, detail = :d, traceback = :t WHERE id = :id"
                    ),
                    {"u": new[0], "d": new[1], "t": new[2], "id": row_id},
                )


def upgrade():
    conn = op.get_bind()
    _hash_onboarding_tokens(conn)
    _clean_activity_logs(conn)
    _clean_error_logs(conn)


def downgrade():
    pass
