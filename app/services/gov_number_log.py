"""Log who encoded / changed SSS, PhilHealth, Pag-IBIG and TIN numbers.

Call snapshot() before changing an EmployeeGovernmentDetails row and
record() after: one GovNumberChange per number that actually changed."""

from datetime import datetime, timedelta

from sqlalchemy.orm import Session

from app.models.gov_number_change import GovNumberChange
from app.utils.user_display import display_name

NUMBERS = ("sss_number", "philhealth_number", "pagibig_number", "tin_number")
LABELS = {
    "sss_number": "SSS",
    "philhealth_number": "PhilHealth",
    "pagibig_number": "Pag-IBIG",
    "tin_number": "TIN",
}
PH = timedelta(hours=8)


def _norm(value) -> str | None:
    return (str(value).strip() or None) if value is not None else None


def snapshot(gov) -> dict:
    return {n: _norm(getattr(gov, n, None)) if gov is not None else None for n in NUMBERS}


def record(db: Session, employee_id: int, before: dict, gov, user, source: str) -> int:
    now = datetime.utcnow()
    count = 0
    for n in NUMBERS:
        old, new = before.get(n), _norm(getattr(gov, n, None))
        if old == new:
            continue
        db.add(
            GovNumberChange(
                employee_id=employee_id,
                field=n,
                old_value=old,
                new_value=new,
                source=source,
                changed_by_user_id=getattr(user, "id", None),
                changed_by_name=display_name(user) if user else None,
                changed_at=now,
            )
        )
        count += 1
    return count


def fmt(dt: datetime | None) -> str | None:
    return (dt + PH).strftime("%b %d, %Y %I:%M %p").replace(" 0", " ") if dt else None


def payload(c: GovNumberChange) -> dict:
    return {
        "id": c.id,
        "field": c.field,
        "label": LABELS.get(c.field, c.field),
        "old_value": c.old_value,
        "new_value": c.new_value,
        "source": c.source,
        "by": c.changed_by_name,
        "at": fmt(c.changed_at),
    }
