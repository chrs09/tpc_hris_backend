"""Finance -> Expenses steps: Create -> Receive -> Pay.

- Create: anyone ticked "Expenses -> Create" on the Org Chart (or
  superadmin) encodes the receipt / expense details. The expense waits
  for receiving (FOR_RECEIVING).
- Receive: anyone ticked "Expenses -> Receive" confirms it (FOR_PAYMENT)
  or returns it to the encoder with a reason (RETURNED). A returned one
  is fixed and sent again (FOR_RECEIVING).
- Pay: the Finance head (head of an Org Chart unit named Finance) or
  superadmin fills countering / payment / AP and marks it paid (PAID).

Expenses made before the steps existed start at FOR_PAYMENT (or PAID /
CANCELLED by their status)."""

from sqlalchemy.orm import Session

FOR_RECEIVING = "FOR_RECEIVING"
RETURNED = "RETURNED"
FOR_PAYMENT = "FOR_PAYMENT"
PAID = "PAID"
CANCELLED = "CANCELLED"

STEP_LABELS = {
    FOR_RECEIVING: "For receiving",
    RETURNED: "Returned",
    FOR_PAYMENT: "For payment",
    PAID: "Paid",
    CANCELLED: "Cancelled",
}

CREATE_KEY = "finance.expense_create"
RECEIVE_KEY = "finance.expense_receive"


def _role(user) -> str:
    return user.role.value if hasattr(user.role, "value") else str(user.role)


def is_superadmin(user) -> bool:
    return _role(user) == "superadmin"


def is_finance_head(db: Session, user) -> bool:
    from app.models.org_unit import OrgUnit

    return (
        db.query(OrgUnit.id)
        .filter(OrgUnit.head_user_id == user.id, OrgUnit.name.ilike("%finance%"))
        .first()
        is not None
    )


def permissions(db: Session, user) -> dict:
    from app.core.dependencies import has_editable_grant

    superadmin = is_superadmin(user)
    return {
        "create": superadmin or has_editable_grant(db, user, [CREATE_KEY]),
        "receive": superadmin or has_editable_grant(db, user, [RECEIVE_KEY]),
        "pay": superadmin or is_finance_head(db, user),
        "superadmin": superadmin,
    }
