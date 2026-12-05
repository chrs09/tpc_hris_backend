# app/api/finance/expense_summary.py
#
# Finance -> Expense Summary (app/services/expense_summary.py): one month's
# spending by category and cost center, trip costs vs lane budgets and the
# open exceptions. Needs finance.expense_summary (or superadmin).

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.orm import Session

from app.core.database import get_db
from app.core.dependencies import require_role_or_module
from app.models.user import User
from app.services import expense_summary as service

router = APIRouter(prefix="/expense-summary", tags=["Expense Summary"])

_require_summary = require_role_or_module(roles=[], module_key="finance.expense_summary")


@router.get("")
def get_expense_summary(
    month: str | None = None,
    db: Session = Depends(get_db),
    current_user: User = Depends(_require_summary),
):
    try:
        return service.summary(db, month)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
