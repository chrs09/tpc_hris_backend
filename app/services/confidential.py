"""Who sees confidential employee data, and the log of reveals.

Two Org Chart ticks (HRIS group; superadmin always has them):
- hris.reveal_ids    -- Reveal: show a full bank account / SSS /
                        PhilHealth / Pag-IBIG / TIN number. Screens get
                        them masked (••••1234); each reveal is logged.
- hris.view_personal -- birthday, birthplace, civil status, religion,
                        height, weight, phone, addresses, family,
                        emergency contacts, references.

Rates and salaries on the employee screens: superadmin only (the old
hris.view_pay tick no longer counts; Payroll pages keep their own page
access).

Everyone always sees their own record in full (My Profile).

Masked values sent back by a form ("••••1234") are ignored when saving
(is_masked), so saving a form never overwrites the real number.
"""

from fastapi import HTTPException
from sqlalchemy.orm import Session

from app.models.confidential_view import ConfidentialView
from app.utils.user_display import display_name

REVEAL_IDS = "hris.reveal_ids"
VIEW_PAY = "hris.view_pay"  # no longer used: pay is superadmin-only
VIEW_PERSONAL = "hris.view_personal"

MASK_CHAR = "•"

BANK_FIELDS = ("account_name", "account_number")
GOVERNMENT_FIELDS = ("sss_number", "philhealth_number", "pagibig_number", "tin_number")
# Applicant onboarding names for the same numbers.
APPLICANT_ID_FIELDS = ("sss", "philhealth", "pagibig", "tin", "account_name", "account_number")


def _role(user) -> str:
    return (getattr(user.role, "value", user.role) or "") if user else ""


def has_access(db: Session, user, key: str) -> bool:
    """Same rules as page access (Org Chart ticks or the role's defaults),
    without raising. Superadmin always."""
    if not user:
        return False
    if _role(user) == "superadmin":
        return True
    from app.core.dependencies import require_role_or_module

    try:
        require_role_or_module(roles=[], module_key=key)(None, user, db)
        return True
    except HTTPException:
        return False


def is_self(user, employee_id) -> bool:
    return bool(user and user.employee_id and employee_id and user.employee_id == employee_id)


def mask(value) -> str | None:
    """'1234-5678-9012' -> '••••9012'. Short values are hidden whole."""
    if value is None or str(value).strip() == "":
        return value
    text = str(value).strip()
    tail = "".join(ch for ch in text if ch.isalnum())[-4:]
    if len(tail) < 4 or len(text) <= 4:
        return MASK_CHAR * 4
    return MASK_CHAR * 4 + tail


def mask_fields(data: dict | None, fields) -> dict | None:
    if not data:
        return data
    return {k: (mask(v) if k in fields else v) for k, v in data.items()}


def is_masked(value) -> bool:
    return isinstance(value, str) and MASK_CHAR in value


def unmasked(value):
    """A value from a form, or None (= leave as is) when it's the masked
    copy the screen was given."""
    return None if is_masked(value) else value


def log_reveal(db: Session, user, subject_type: str, subject_id: int, subject_name: str | None,
               what: str, source: str | None) -> None:
    db.add(
        ConfidentialView(
            user_id=getattr(user, "id", None),
            user_name=display_name(user),
            subject_type=subject_type,
            subject_id=subject_id,
            subject_name=(subject_name or "")[:200] or None,
            what=what,
            source=(source or "")[:60] or None,
        )
    )
    db.commit()


def access_flags(db: Session, user, employee_id: int | None = None) -> dict:
    """What this user may see on an employee's record (sent to screens)."""
    own = is_self(user, employee_id)
    return {
        "is_self": own,
        "can_reveal_ids": own or has_access(db, user, REVEAL_IDS),
        # Superadmin only (plus your own record).
        "can_view_pay": own or _role(user) == "superadmin",
        "can_view_personal": own or has_access(db, user, VIEW_PERSONAL),
    }
