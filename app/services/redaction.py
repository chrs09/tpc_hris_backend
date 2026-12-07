"""Keeps confidential data out of System Logs, Error Logs and Slack alerts.

What's hidden (shown as •••):
- Secrets: passwords, tokens, OTPs (any key matching SECRET_KEY_RE).
- Bank and government ID numbers, pay figures and personal details,
  by field name (SENSITIVE_KEYS) wherever they appear.
- Every value in the personal-data tables (SENSITIVE_TABLES), except the
  ids, dates and flags that say which record changed (_keeps_value).
- The token in a public onboarding link's URL.

A log still says which fields changed, just not to what.
No imports from the app, so alembic migrations can use it too.
"""

import re

MASK = "•••"

SECRET_KEY_RE = re.compile(
    r"(password|passwd|token|secret|otp|api_key|authorization|hashed|signature)", re.I
)

SENSITIVE_KEYS = {
    # Bank and government IDs
    "account_number", "account_name",
    "sss", "sss_number", "philhealth", "philhealth_number",
    "pagibig", "pagibig_number", "tin", "tin_number",
    # Pay
    "daily_rate", "monthly_basic", "monthly_allow", "daily_allowance",
    "salary", "current_salary", "expected_salary", "salary_history",
    "gross_pay", "net_pay", "total_gross", "total_net", "snapshot",
    # Personal
    "birthday", "birth_date", "birthdate", "birthplace", "religion",
    "height", "weight", "civil_status", "contact_number",
    "current_address", "provincial_address",
    "spouse", "spouse_name", "father_name", "mother_name",
    "emergency_contact_name", "emergency_contact_number",
    # Lists of people (references, contacts): hidden whole
    "references", "character_references", "emergency_contacts",
}

SENSITIVE_TABLES = {
    "tpc_employee_bank",
    "tpc_employee_government_details",
    "tpc_employee_personal_details",
    "tpc_employee_family_details",
    "tpc_employee_emergency_contacts",
    "tpc_employee_references",
    "tpc_applicant_onboarding",
    "tpc_applicant_references",
    "tpc_gov_number_changes",
    "payroll_deductions",
}

# Columns of a sensitive table that only identify the record.
_PLAIN_COLUMNS = {
    "field", "source", "changed_by_name", "bank_type", "cutoff_period",
    "department", "segment", "is_submitted",
}

_ONBOARDING_PATH_RE = re.compile(r"(/applicant-onboarding/)[^/?#]+")


def _keeps_value(column: str) -> bool:
    return (
        column == "id"
        or column.endswith("_id")
        or column.endswith("_at")
        or column.startswith("has_")
        or column in _PLAIN_COLUMNS
    )


def is_sensitive(key, table: str | None = None) -> bool:
    """True when a field's value mustn't be logged."""
    name = str(key).lower()
    if SECRET_KEY_RE.search(name) or name in SENSITIVE_KEYS:
        return True
    return table in SENSITIVE_TABLES and not _keeps_value(name)


def redact(data):
    """Hide secrets and confidential fields anywhere in a JSON body."""
    if isinstance(data, dict):
        return {k: (MASK if is_sensitive(k) else redact(v)) for k, v in data.items()}
    if isinstance(data, list):
        return [redact(v) for v in data[:200]]
    return data


def mask_path(path: str) -> str:
    """The onboarding link's token is a password for that form."""
    return _ONBOARDING_PATH_RE.sub(r"\1" + MASK, path or "")


def redact_validation_errors(errors):
    """Pydantic 422 errors echo what was sent ("input"); hide it when the
    field is confidential, and hide confidential keys inside it."""
    if not isinstance(errors, list):
        return errors
    out = []
    for err in errors:
        if not isinstance(err, dict):
            out.append(err)
            continue
        err = dict(err)
        loc = err.get("loc") or ()
        if any(is_sensitive(part) for part in loc if isinstance(part, str)):
            err["input"] = MASK
        elif "input" in err:
            err["input"] = redact(err["input"])
        out.append(err)
    return out


# SQLAlchemy errors print the statement's values as "[parameters: ...]".
_SQL_PARAMS_RE = re.compile(r"\[parameters: .*?\](?=\s*(\(Background|$))", re.S)


def strip_sql_parameters(text):
    if not text:
        return text
    return _SQL_PARAMS_RE.sub("[parameters: hidden]", text)
