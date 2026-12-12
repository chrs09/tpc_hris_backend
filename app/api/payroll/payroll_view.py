# app/api/payroll/payroll_view.py
#
# Payroll overview -- superadmin only, read-only.
#
# A whole-company view of every pay run and its saved figures for the
# superadmin: read-only (no status changes, no edits). Unlike the scoped
# /payroll-runs endpoints it ignores payroll-group scoping, so it shows
# every group and every employee row in one place -- useful when a
# payroll grant is limited to certain groups but the owner needs the full
# picture. Role-gated like any other endpoint and listed in the API docs.

import json

from fastapi import APIRouter, Depends, Query
from sqlalchemy.orm import Session

from app.core.database import get_db
from app.core.dependencies import require_superadmin
from app.models.payroll_run import PayrollRun
from app.models.user import User
from app.utils.user_display import display_name

router = APIRouter(
    prefix="/payroll/payroll-view",
    tags=["Payroll View"],
)


def _names(db: Session, ids) -> dict:
    ids = {i for i in ids if i}
    if not ids:
        return {}
    return {u.id: display_name(u) for u in db.query(User).filter(User.id.in_(ids)).all()}


@router.get("")
def list_pay_runs(
    db: Session = Depends(get_db),
    _: User = Depends(require_superadmin),
):
    """Every pay run across every group and status, newest cutoff first,
    with grand totals. No snapshot rows (use /snapshot for one run)."""
    runs = (
        db.query(PayrollRun)
        .order_by(PayrollRun.period_end.desc(), PayrollRun.department)
        .all()
    )
    names = _names(db, [r.generated_by for r in runs])
    rows = [
        {
            "department": run.department,
            "cutoff_period": run.cutoff_period,
            "period_start": run.period_start.isoformat() if run.period_start else None,
            "period_end": run.period_end.isoformat() if run.period_end else None,
            "status": run.status,
            "pay_date": run.pay_date.isoformat() if run.pay_date else None,
            "employee_count": run.employee_count or 0,
            "total_gross": float(run.total_gross or 0),
            "total_net": float(run.total_net or 0),
            "generated_at": run.generated_at.isoformat() if run.generated_at else None,
            "generated_by": names.get(run.generated_by),
            "has_snapshot": bool(run.snapshot),
            "created_at": run.created_at.isoformat() if run.created_at else None,
        }
        for run in runs
    ]
    return {
        "runs": rows,
        "total_runs": len(rows),
        "grand_gross": round(sum(r["total_gross"] for r in rows), 2),
        "grand_net": round(sum(r["total_net"] for r in rows), 2),
    }


@router.get("/snapshot")
def pay_run_snapshot(
    department: str = Query(...),
    cutoff_period: str = Query(...),
    db: Session = Depends(get_db),
    _: User = Depends(require_superadmin),
):
    """The full saved figures for one run ({rows, period, ...}), every
    employee included, or null if it was never generated."""
    run = (
        db.query(PayrollRun)
        .filter(
            PayrollRun.department == department,
            PayrollRun.cutoff_period == cutoff_period,
        )
        .first()
    )
    if not run or not run.snapshot:
        return None
    return json.loads(run.snapshot)
