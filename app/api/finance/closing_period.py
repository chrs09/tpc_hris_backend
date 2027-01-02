"""Finance -> Closing Period: close a month after it ends, reopen it with a
reason. Rules: app/services/closing_period.py."""

import json

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy.orm import Session

from app.core.database import get_db
from app.core.dependencies import get_current_user, require_role_or_module
from app.models.closing_log import ClosingLog
from app.models.user import User
from app.services import closing_period as P
from app.utils.user_display import display_name

router = APIRouter(prefix="/closing-period", tags=["closing-period"])

_require_view = require_role_or_module(roles=["superadmin"], module_key=P.KEY)


def _require_close(
    db: Session = Depends(get_db), current_user: User = Depends(get_current_user)
) -> User:
    if not P.can_close(db, current_user):
        raise HTTPException(
            status_code=403, detail="You need Finance → Closing Period on the Org Chart to do this."
        )
    return current_user


def _iso(day):
    return day.isoformat() if day else None


@router.get("")
def get_status(db: Session = Depends(get_db), current_user: User = Depends(get_current_user)):
    """The closing date. `due` = last month's end when it's not closed yet,
    only for those who can close it (the sidebar reminder)."""
    can = P.can_close(db, current_user)
    return {
        "closed_through": _iso(P.closed_through(db)),
        "can_close": can,
        "due": _iso(P.due_month_end(db)) if can else None,
    }


@router.get("/checklist")
def get_checklist(month: str, db: Session = Depends(get_db), _user: User = Depends(_require_view)):
    return P.checklist(db, P.month_end(P.parse_month(month)))


@router.get("/log")
def get_log(db: Session = Depends(get_db), _user: User = Depends(_require_view)):
    rows = db.query(ClosingLog).order_by(ClosingLog.id.desc()).limit(200).all()
    users = {u.id: display_name(u) for u in db.query(User).filter(User.id.in_({r.user_id for r in rows} or {0}))}
    return [
        {
            "id": r.id,
            "action": r.action,
            "closed_before": _iso(r.closed_before),
            "closed_through": _iso(r.closed_through),
            "note": r.note,
            "open_items": json.loads(r.open_items or "[]"),
            "by": users.get(r.user_id),
            "at": r.created_at.isoformat() + "Z",
        }
        for r in rows
    ]


class CloseIn(BaseModel):
    month: str  # "YYYY-MM"
    note: str | None = None


class ReopenIn(BaseModel):
    month: str  # reopened from this month on
    reason: str


@router.post("/close")
def close_month(payload: CloseIn, db: Session = Depends(get_db), user: User = Depends(_require_close)):
    row = P.close(db, P.parse_month(payload.month), user, payload.note)
    return {"closed_through": _iso(row.closed_through)}


@router.post("/reopen")
def reopen_month(payload: ReopenIn, db: Session = Depends(get_db), user: User = Depends(_require_close)):
    row = P.reopen(db, P.parse_month(payload.month), user, payload.reason)
    return {"closed_through": _iso(row.closed_through)}
