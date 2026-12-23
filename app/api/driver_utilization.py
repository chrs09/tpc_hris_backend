"""HRIS -> Driver Utilization (app/services/driver_utilization.py).
Superadmin, or the "hris.driver_utilization" Org Chart tick."""

from datetime import date

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.orm import Session

from app.core.database import get_db
from app.core.dependencies import require_role_or_module
from app.models.user import User

router = APIRouter(prefix="/driver-utilization", tags=["driver-utilization"])


@router.get("")
def get_driver_utilization(
    date_from: date,
    date_to: date,
    kind: str | None = None,
    db: Session = Depends(get_db),
    current_user: User = Depends(
        require_role_or_module(roles=["superadmin"], module_key="hris.driver_utilization")
    ),
):
    from app.services import driver_utilization

    if date_to < date_from:
        raise HTTPException(status_code=400, detail="The end date is before the start date.")
    if (date_to - date_from).days > 366:
        raise HTTPException(status_code=400, detail="Pick a period of one year or less.")
    return driver_utilization.report(db, date_from, date_to, kind if kind in ("Driver", "Helper") else None)
