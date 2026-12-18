"""
Days still counted Absent for short duty after an approved time correction.

Before Dec 18, 2026 approving a time correction saved the new times but
didn't check the day's short duty again, so e.g. a wrong time in (06:03 PM
instead of 08:08 AM) kept the day Absent after it was corrected. New
approvals check it now (app/api/attendance.recheck_short_duty); this goes
back over approved corrections and fixes the days they left behind.

    python -m scripts.recheck_short_duty_corrections            # list only
    python -m scripts.recheck_short_duty_corrections --apply    # fix them

A fixed day goes back to Present (in the day's change history, by no one,
with the correction's number) and its short-duty review closes when
nothing else on the time out needs a look. Days in a locked or paid
payroll are listed but left alone.
"""

import argparse

import app.models  # noqa: F401  (register every model before querying)
from fastapi import HTTPException

from app.api.attendance import _ph_stamp, recheck_short_duty
from app.core.database import SessionLocal
from app.models.attendance import AttendanceRecord
from app.models.time_correction import TimeCorrectionRequest
from app.services.payroll_lock import ensure_unlocked


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--apply", action="store_true", help="save the fixes")
    args = parser.parse_args()

    db = SessionLocal()
    try:
        corrections = (
            db.query(TimeCorrectionRequest)
            .filter(TimeCorrectionRequest.status == "approved")
            .order_by(TimeCorrectionRequest.id.desc())
            .all()
        )
        seen = set()
        fixed = still_short = locked = 0
        for c in corrections:
            key = (c.employee_id, c.attendance_date)
            if key in seen:
                continue
            seen.add(key)
            record = (
                db.query(AttendanceRecord)
                .filter(
                    AttendanceRecord.employee_id == c.employee_id,
                    AttendanceRecord.attendance_date == c.attendance_date,
                )
                .first()
            )
            if not record or not record.short_duty:
                continue
            emp = record.employee
            name = f"{emp.first_name} {emp.last_name}" if emp else f"employee #{c.employee_id}"
            times = f"{_ph_stamp(record.check_in_time)} -> {_ph_stamp(record.check_out_time)}"
            try:
                ensure_unlocked(db, c.employee_id, c.attendance_date, "attendance")
            except HTTPException:
                locked += 1
                print(f"LOCKED   {c.attendance_date} {name} ({times}) -- payroll locked, left alone")
                continue
            if recheck_short_duty(db, record, None, f"Time correction #{c.id} re-checked (short duty)"):
                fixed += 1
                print(
                    f"FIX      {c.attendance_date} {name} ({times}) -> Present, "
                    f"time out review {record.time_out_face_review_status}"
                )
            else:
                still_short += 1
                print(f"SHORT    {c.attendance_date} {name} ({times}) -- still under the minimum")
        if args.apply:
            db.commit()
            print(f"\nSaved: {fixed} fixed, {still_short} still short, {locked} locked.")
        else:
            db.rollback()
            print(
                f"\nNothing saved: {fixed} would be fixed, {still_short} still short, "
                f"{locked} locked. Run with --apply to fix."
            )
    finally:
        db.close()


if __name__ == "__main__":
    main()
