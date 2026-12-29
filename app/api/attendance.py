import logging
import math
import re
import pytz

from collections import defaultdict
from datetime import datetime, date, timedelta
from zoneinfo import ZoneInfo

from fastapi import (
    BackgroundTasks,
    Body,
    APIRouter,
    Depends,
    HTTPException,
    UploadFile,
    File,
    Form,
    Query,
)
from sqlalchemy import and_, func, or_
from sqlalchemy.orm import Session, joinedload

from app.models.route_ride import RouteRide
from app.services.route_ride import ride_day, ride_rates
from app.core.database import get_db
from app.core.dependencies import (
    get_current_user,
    has_editable_grant,
    require_role_or_module,
    require_superadmin,
    require_superadmin_or_editable,
)
from app.models.attendance import AttendanceRecord
from app.models.attendance_adjustment import AttendanceAdjustment
from app.models.time_correction import TimeCorrectionRequest
from app.services.attendance_alerts import on_time_in
from app.utils.user_display import display_name
from app.models.employees import Employee
from app.models.user import User
from app.models.trips import Trip
from app.models.trip_helper import TripHelper
from app.models.files import File as FileModel
from app.services.trip_rates import (
    carry_rates_for,
    category_label,
    load_carry_rates,
    load_rules,
    resolve_trip_rates,
)
from app.services.payroll_lock import ensure_unlocked
from app.services.file_service import FileService, _watermark_timestamp
from app.services.face_recognition_service import FaceRecognitionService
from app.services.photo_orientation import PHOTO_SIDES, rescore_side, rotate_stored_photo
from app.services.approval_chain import (
    acting_index,
    # Attendance: a head's team plus the people from Also covers.
    attendance_team_scope as _team_scope,
    effective_step,
    log_skipped,
    can_view_all_payroll,
    attendance_team_scope as team_scope,
    append_log,
    describe_chain,
    dump_chain,
    load_json_list,
    resolve_chain,
)
from app.schemas.attendance import (
    AttendanceCreate,
    AttendanceResponse,
    AttendanceUpdate,
    BulkAttendanceMixed,
    AttendanceTimeAdjust,
)

from app.utils.timezone import utc_to_ph, utc_to_ph_date
from pydantic import BaseModel

router = APIRouter(prefix="/attendance", tags=["Attendance"])

logger = logging.getLogger("attendance")

ATTENDANCE_MODULE_KEYS = (
    "hris.attendance",
    "hris.attendance_list_view",
    "hris.attendance_grid_view",
)


def _can_view_all_attendance(db: Session, user: User) -> bool:
    """Same rule as the web sidebar's Attendance item: superadmin; an
    employee whose access is set on the Org Chart only via an Attendance
    grant; otherwise the default "admin" role."""
    role = (getattr(user.role, "value", user.role) or "").lower()
    if role == "superadmin":
        return True
    employee = (
        db.query(Employee).filter(Employee.id == user.employee_id).first()
        if user.employee_id
        else None
    )
    if employee and employee.has_custom_module_access:
        from app.models.employee_module_access import EmployeeModuleAccess

        return (
            db.query(EmployeeModuleAccess.id)
            .filter(
                EmployeeModuleAccess.employee_id == employee.id,
                EmployeeModuleAccess.module_key.in_(ATTENDANCE_MODULE_KEYS),
            )
            .first()
            is not None
        )
    return role == "admin"

PH_TZ = pytz.timezone("Asia/Manila")
UTC = pytz.utc

def calculate_distance_meters(lat1, lon1, lat2, lon2):
    radius = 6371000

    phi1 = math.radians(lat1)
    phi2 = math.radians(lat2)

    delta_phi = math.radians(lat2 - lat1)
    delta_lambda = math.radians(lon2 - lon1)

    a = (
        math.sin(delta_phi / 2) ** 2
        + math.cos(phi1) * math.cos(phi2) * math.sin(delta_lambda / 2) ** 2
    )

    c = 2 * math.atan2(math.sqrt(a), math.sqrt(1 - a))

    return radius * c


def attendance_locations_for(db: Session, employee_id: int | None = None):
    """(locations, assigned) -- the active Attendance Locations this
    employee may time in/out from: the ones assigned to them on HRIS ->
    Attendance Locations, or every active one when none are assigned."""
    from app.models.attendance_location import AttendanceLocation

    active = (
        db.query(AttendanceLocation)
        .filter(AttendanceLocation.is_active.is_(True))
        .all()
    )
    if employee_id:
        employee = db.query(Employee).filter(Employee.id == employee_id).first()
        assigned_ids = {
            int(i) for i in load_json_list(employee.attendance_location_ids if employee else None)
        }
        mine = [location for location in active if location.id in assigned_ids]
        if mine:
            return mine, True
    return active, False


def find_nearest_allowed_attendance_location(
    db: Session,
    latitude: float,
    longitude: float,
    employee_id: int | None = None,
):
    """(nearest, distance_m, inside) among the locations this employee may
    use. nearest is {"name", "radius_meters", "assigned"} or None."""
    locations, assigned = attendance_locations_for(db, employee_id)
    nearest = None
    nearest_distance = None

    for location in locations:
        distance = calculate_distance_meters(
            latitude, longitude, location.latitude, location.longitude
        )
        if nearest_distance is None or distance < nearest_distance:
            nearest_distance = distance
            nearest = location

    if not nearest:
        return None, None, False

    return (
        {
            "name": nearest.name,
            "radius_meters": nearest.radius_meters,
            "assigned": assigned,
        },
        nearest_distance,
        nearest_distance <= nearest.radius_meters,
    )


def check_attendance_geofence(
    db: Session, latitude: float, longitude: float, employee_id: int | None = None
):
    """Where a time in/out happened relative to the employee's attendance
    locations (their assigned ones, else every active one). Never refuses --
    returns (outside, note, photo_label): `note` explains the flag for
    reviewers, `photo_label` is the line burned onto the selfie."""
    nearest, distance, allowed = find_nearest_allowed_attendance_location(
        db, latitude, longitude, employee_id
    )
    if not nearest:
        return True, "Outside geofence (no attendance locations set up).", (
            "Outside geofence"
        )
    meters = int(round(distance))
    if allowed:
        return False, None, f"{nearest['name']} ({meters}m)"
    where = "assigned location" if nearest["assigned"] else "geofence"
    return (
        True,
        (
            f"Outside {where}: {meters}m from {nearest['name']} "
            f"(allowed {nearest['radius_meters']}m)."
        ),
        f"Outside {where} - nearest: {nearest['name']} ({meters}m)",
    )


def flag_side_for_geofence(record, side: str, outside: bool, note: str | None):
    """Saves the geofence result on one side of the record and, when
    outside, sends that side to the existing review (Approve/Reject on
    the Attendance grid) -- keeping any face-check problem already there
    and adding the geofence reason in front of it."""
    setattr(record, f"{side}_outside_geofence", outside)
    setattr(record, f"{side}_geofence_note", note)
    if not outside:
        return
    status = getattr(record, f"{side}_face_review_status")
    reason = getattr(record, f"{side}_face_review_reason")
    if status not in ("NEEDS_REVIEW", "FACE_MATCH_FAILED", "NO_PROFILE_PHOTO"):
        setattr(record, f"{side}_face_review_status", "NEEDS_REVIEW")
    setattr(
        record,
        f"{side}_face_review_reason",
        f"{note} {reason}".strip() if reason else note,
    )


# A side in one of these still needs someone to approve or reject it.
# MISSED_TIME_OUT: forgot to time out -- the time they say they left is
# waiting for the attendance approvers (see file_missed_time_out).
REVIEW_PENDING_STATUSES = (
    "NEEDS_REVIEW",
    "FACE_MATCH_FAILED",
    "NO_PROFILE_PHOTO",
    "MISSED_TIME_OUT",
)


# =========================
# MINIMUM HOURS OF DUTY -- a time out sooner than the employee's minimum
# (their own, else the company default on HRIS -> Attendance Locations)
# is still saved, but the day is set to Absent and the time out goes to
# the attendance approvers. Approving it puts the day back to Present;
# rejecting leaves it Absent. Stops "time in, time out a minute later"
# from counting as a day of work.
# =========================
MIN_DUTY_SETTING = "attendance_min_duty_minutes"


def company_min_duty_minutes(db: Session) -> int:
    from app.models.app_setting import AppSetting

    setting = db.query(AppSetting).filter(AppSetting.key == MIN_DUTY_SETTING).first()
    try:
        return max(0, int(setting.value)) if setting else 0
    except ValueError:
        return 0


def _hours_minutes(minutes: int) -> str:
    return f"{minutes // 60} h {minutes % 60:02d} m"


def apply_short_duty(db: Session, record) -> str | None:
    """Flags a too-short day (see above). Returns the note, or None."""
    if not record.check_in_time or not record.check_out_time:
        return None
    employee = record.employee or (
        db.query(Employee).filter(Employee.id == record.employee_id).first()
    )
    minimum = (
        employee.min_duty_minutes
        if employee is not None and employee.min_duty_minutes is not None
        else company_min_duty_minutes(db)
    )
    if not minimum or minimum <= 0:
        return None
    minutes = max(0, int((record.check_out_time - record.check_in_time).total_seconds() // 60))
    if minutes >= minimum:
        return None

    note = (
        f"Short duty: {_hours_minutes(minutes)} on duty (minimum "
        f"{_hours_minutes(minimum)}) -- counted Absent until approved."
    )
    record.short_duty = True
    record.status = "Absent"
    status = record.time_out_face_review_status
    reason = record.time_out_face_review_reason
    if status not in REVIEW_PENDING_STATUSES:
        record.time_out_face_review_status = "NEEDS_REVIEW"
    record.time_out_face_review_reason = f"{note} {reason}".strip() if reason else note
    return note


_SHORT_DUTY_NOTE = re.compile(r"Short duty: .*? -- counted Absent until approved\.\s*")


def recheck_short_duty(db: Session, record, user, reason: str) -> bool:
    """After the times change (an approved time correction), checks a
    short-duty day again. Long enough now: the flag and its note go, the
    day is Present again, and if nothing else on the time out needs a look
    (outside the work area, no work photo, face check) its review closes.
    Still short: the note shows the new duration. True when it cleared."""
    if not record.short_duty:
        return False
    old_reason = record.time_out_face_review_reason or ""
    stripped = _SHORT_DUTY_NOTE.sub("", old_reason).strip()
    record.short_duty = False
    record.time_out_face_review_reason = stripped or None
    if apply_short_duty(db, record):
        # Still too short -- apply_short_duty put the updated note back.
        return False

    if record.status == "Absent":
        log_adjustment(db, record, "status", "Absent", "Present", user, reason)
        record.status = "Present"
    other_issue = (
        bool(record.time_out_outside_geofence)
        or NO_PROOF_NOTE in stripped
        or (bool(stripped) and not stripped.startswith("Face matched"))
    )
    if record.time_out_face_review_status == "NEEDS_REVIEW" and not other_issue:
        record.time_out_face_review_status = "AUTO_APPROVED"
        record.time_out_review_chain = None
        record.time_out_review_step = 0
    return True

# =========================
# MISSED TIME OUT -- forgot to time out. At their next time in (phone or
# kiosk) they must first enter when they left and why; that goes to the
# Org Chart attendance approvers, who can change the time and approve
# (only then is the time out saved). A head can also set it themselves
# before it's filed (Approvals -> Attendance).
# =========================
MISSED_LOOKBACK_DAYS = 7
# Self-clocked days only -- drivers' attendance comes from their trips.
SELF_CLOCKED_METHODS = ("SELFIE", "KIOSK_SELFIE")


def _ph_today() -> date:
    return datetime.now(ZoneInfo("Asia/Manila")).date()


def missed_time_out_query(db: Session):
    """Open self-clocked days in the look-back window, not yet filed (a
    pending time correction with a time out counts as filed)."""
    today = _ph_today()
    corrected = (
        db.query(TimeCorrectionRequest.id)
        .filter(
            TimeCorrectionRequest.employee_id == AttendanceRecord.employee_id,
            TimeCorrectionRequest.attendance_date == AttendanceRecord.attendance_date,
            TimeCorrectionRequest.status == "pending",
            TimeCorrectionRequest.time_out.isnot(None),
        )
        .exists()
    )
    return db.query(AttendanceRecord).filter(
        AttendanceRecord.attendance_date < today,
        AttendanceRecord.attendance_date >= today - timedelta(days=MISSED_LOOKBACK_DAYS),
        AttendanceRecord.check_in_time.isnot(None),
        AttendanceRecord.check_out_time.is_(None),
        AttendanceRecord.missed_out_filed_at.is_(None),
        AttendanceRecord.attendance_method.in_(SELF_CLOCKED_METHODS),
        ~corrected,
    )


def _is_locked(db: Session, record) -> bool:
    """A day inside locked / paid payroll can't be changed any more, so
    it isn't asked for (HR handles it)."""
    try:
        ensure_unlocked(db, record.employee_id, record.attendance_date, "attendance")
        return False
    except HTTPException:
        return True


def open_missed_records(db: Session, employee_id: int | None = None) -> list:
    query = missed_time_out_query(db)
    if employee_id is not None:
        query = query.filter(AttendanceRecord.employee_id == employee_id)
    records = query.order_by(AttendanceRecord.attendance_date.asc()).all()
    return [r for r in records if not _is_locked(db, r)]


def find_missed_time_out(db: Session, employee_id: int | None):
    """The oldest day this employee still has to file a time out for."""
    if not employee_id:
        return None
    records = open_missed_records(db, employee_id)
    return records[0] if records else None


def missed_payload(record) -> dict | None:
    if not record:
        return None
    return {
        "attendance_id": record.id,
        "attendance_date": str(record.attendance_date),
        "date_label": record.attendance_date.strftime("%a, %b %d"),
        "time_in": format_attendance_time_only(record.check_in_time),
    }


def missed_list_payload(db: Session, employee_id: int | None) -> list:
    """Every open earlier day (oldest first) -- the kiosk asks for all of
    them at once before today's time in."""
    if not employee_id:
        return []
    return [missed_payload(r) for r in open_missed_records(db, employee_id)]


def ensure_not_per_trip(db: Session, employee) -> None:
    """Drivers / helpers paid per trip don't time in: no work schedule
    (shown as "Per Trip") or a trip-based one (e.g. Driver Sched). Their
    pay comes from their trips, so a selfie time in is refused."""
    if employee is None:
        return
    template = employee.schedule_template
    if employee.schedule_template_id is not None and not (template and template.is_trip_based):
        return
    raise HTTPException(
        status_code=403,
        detail="No time in needed: you're on a per-trip schedule, so you're paid by your trips, not by attendance.",
    )


def ensure_no_missed_time_out(db: Session, employee_id: int | None):
    record = find_missed_time_out(db, employee_id)
    if record:
        raise HTTPException(
            status_code=409,
            detail=(
                f"You didn't time out on {record.attendance_date:%a, %b %d}. "
                "Enter your time out for that day first."
            ),
        )


def _missed_time_utc(record, hhmm: str) -> datetime:
    """"18:30" on the record's day (PH) -> naive UTC. Earlier than the
    time in = the next morning (a night shift). Can't be in the future."""
    try:
        clock = datetime.strptime((hhmm or "").strip(), "%H:%M").time()
    except ValueError:
        raise HTTPException(status_code=400, detail="Enter the time out as HH:MM (24-hour).")
    local = PH_TZ.localize(datetime.combine(record.attendance_date, clock))
    check_in = record.check_in_time
    if check_in is not None:
        check_in_utc = check_in if check_in.tzinfo else UTC.localize(check_in)
        if local <= check_in_utc:
            local = PH_TZ.localize(
                datetime.combine(record.attendance_date + timedelta(days=1), clock)
            )
    out_utc = local.astimezone(UTC)
    if out_utc > datetime.now(UTC):
        raise HTTPException(status_code=400, detail="The time out can't be in the future.")
    return out_utc.replace(tzinfo=None)


MISSED_OUT_REFERENCE = "MISSED_TIME_OUT_REFERENCE"
REFERENCE_NOTE = "Reference attached."


def file_missed_time_out(
    db: Session, record, hhmm: str, reason: str, user: User | None, has_reference: bool = False
):
    """has_reference: a reference file comes with it (kiosk) -- then the
    reason can be left out."""
    reason = (reason or "").strip() or (REFERENCE_NOTE if has_reference else "")
    if not reason:
        raise HTTPException(status_code=400, detail="Say why you didn't time out.")
    if record.check_out_time is not None or record.missed_out_filed_at is not None:
        raise HTTPException(status_code=400, detail="That day's time out is already in.")
    ensure_unlocked(db, record.employee_id, record.attendance_date, "attendance")
    requested = _missed_time_utc(record, hhmm)
    record.missed_out_requested_at = requested
    record.missed_out_reason = reason[:1000]
    record.missed_out_filed_at = datetime.utcnow()
    record.time_out_face_review_status = "MISSED_TIME_OUT"
    record.time_out_face_review_reason = (
        f"Forgot to time out -- says they left at "
        f"{format_attendance_time_only(requested)}: {reason}"
    )[:1000]
    if user is not None:
        record.time_out_review_log = append_log(
            record.time_out_review_log, user, "filed", f"Left at {format_attendance_time_only(requested)}: {reason}"
        )
    start_attendance_review(db, record, "time_out")


def start_attendance_review(db: Session, record, side: str):
    """If this side needs review, work out who approves it from the Org
    Chart (heads with Attendance ticked, layer by layer). No chain =
    only superadmin / an Attendance grid "Can edit" grant, as before."""
    if getattr(record, f"{side}_face_review_status") not in REVIEW_PENDING_STATUSES:
        return
    employee = record.employee or (
        db.query(Employee).filter(Employee.id == record.employee_id).first()
    )
    user = db.query(User).filter(User.employee_id == record.employee_id).first()
    chain = resolve_chain(db, employee, user, "attendance")
    setattr(record, f"{side}_review_chain", dump_chain(chain))
    setattr(record, f"{side}_review_step", 0)


WORK_PROOF_MAX_BYTES = 50 * 1024 * 1024
NO_PROOF_NOTE = "No work photo/video uploaded."


def work_report_head(db: Session, employee_id: int | None, user: User | None) -> int | None:
    """The immediate head who checks this person's work accomplished --
    the first head above them whose Org Chart unit ticks "Work
    accomplished". None = they don't need to report it."""
    if not employee_id:
        return None
    employee = db.query(Employee).filter(Employee.id == employee_id).first()
    chain = resolve_chain(db, employee, user, "work_report")
    return chain[0] if chain else None


def check_work_report(db: Session, record, employee_id: int, user, work_accomplished, proof):
    """Validates and saves the work accomplished typed at time out.
    Returns (head_id, proof or None, missing_proof). Text is required
    when their head checks work; the photo/video proof is optional."""
    head_id = work_report_head(db, employee_id, user)
    text = (work_accomplished or "").strip()
    if head_id and not text:
        raise HTTPException(
            status_code=400, detail="Please write what you worked on today."
        )
    record.work_accomplished = text[:2000] or None
    if proof is not None and not (proof.filename or "").strip():
        proof = None
    if proof is not None:
        kind = (proof.content_type or "").split("/")[0]
        if kind not in ("image", "video"):
            raise HTTPException(
                status_code=400, detail="Work proof must be a photo or a video."
            )
        proof.file.seek(0, 2)
        size = proof.file.tell()
        proof.file.seek(0)
        if size > WORK_PROOF_MAX_BYTES:
            raise HTTPException(
                status_code=400,
                detail="The video is too large (50 MB max). Record a shorter one.",
            )
    missing = bool(head_id) and proof is None
    record.work_proof_missing = missing if head_id else None
    return head_id, proof, missing


def review_time_out(db: Session, record, head_id, missing_proof: bool):
    """Starts the time-out review. A missing work proof sends it to the
    immediate head who checks work -- unless something else (outside
    the work area, face check) already needs the attendance approvers."""
    already_flagged = record.time_out_face_review_status in REVIEW_PENDING_STATUSES
    if missing_proof:
        reason = record.time_out_face_review_reason
        record.time_out_face_review_status = "NEEDS_REVIEW"
        record.time_out_face_review_reason = (
            f"{reason} {NO_PROOF_NOTE}".strip() if reason else NO_PROOF_NOTE
        )
    start_attendance_review(db, record, "time_out")
    if missing_proof and (not already_flagged or not record.time_out_review_chain):
        record.time_out_review_chain = dump_chain([head_id])
        record.time_out_review_step = 0


def save_work_proof(db: Session, file_service, record, proof, label, lat, lng, uploader_id):
    if proof is None:
        return
    db.add(
        FileModel(
            entity_type="attendance",
            entity_id=record.id,
            document_type="WORK_PROOF",
            file_url=file_service.upload(
                _watermark_timestamp(proof, label, lat, lng),
                f"attendance/{record.id}/work-proof",
            ),
            uploaded_by=uploader_id,
        )
    )


def _ph_stamp(value) -> str | None:
    """A stored (UTC) time as PH "YYYY-MM-DD 08:05 AM", for the log."""
    if not value:
        return None
    if value.tzinfo is not None:
        value = value.astimezone(UTC).replace(tzinfo=None)
    return (value + timedelta(hours=8)).strftime("%Y-%m-%d %I:%M %p")


def log_adjustment(db: Session, record, field: str, old, new, user, reason=None):
    """One line of the attendance audit trail (AttendanceAdjustment)."""
    if old == new:
        return
    db.add(
        AttendanceAdjustment(
            attendance_id=record.id,
            field=field,
            old_value=None if old is None else str(old)[:255],
            new_value=None if new is None else str(new)[:255],
            reason=(reason or "").strip() or None,
            changed_by_user_id=user.id if user else None,
        )
    )


def _is_superadmin_user(user) -> bool:
    return (getattr(user.role, "value", user.role) or "") == "superadmin"


def ensure_not_self(user, employee_id: int):
    """Nobody but a superadmin edits or approves their own attendance."""
    if user and user.employee_id and user.employee_id == employee_id and not _is_superadmin_user(user):
        raise HTTPException(
            status_code=403,
            detail="You can't edit your own attendance. Ask your head or a superadmin.",
        )


def ensure_in_team(db: Session, user, employee_id: int):
    """Org chart heads only act on their own people (team_scope, plus
    Also covers). Nobody but a superadmin acts on their own record."""
    ensure_not_self(user, employee_id)
    scope = team_scope(db, user)
    if scope is not None and employee_id not in scope["employee_ids"]:
        raise HTTPException(
            status_code=403,
            detail="This employee isn't in your team on the Org Chart.",
        )


def format_attendance_time_only(value):
    if not value:
        return None

    if value.tzinfo is None:
        value = UTC.localize(value)

    ph_time = value.astimezone(PH_TZ)

    return ph_time.strftime("%I:%M %p")


def create_attendance_record(
    db: Session,
    employee_id: int,
    status: str,
    remarks: str | None,
    user_id: int | None,
    attendance_date: date,
):
    existing = (
        db.query(AttendanceRecord)
        .filter(
            AttendanceRecord.employee_id == employee_id,
            AttendanceRecord.attendance_date == attendance_date,
        )
        .first()
    )

    if existing:
        return None

    record = AttendanceRecord(
        employee_id=employee_id,
        status=status,
        attendance_date=attendance_date,
        check_in_time=datetime.utcnow(),
        attendance_method="MANUAL",
        created_by_user_id=user_id,
        remarks=remarks,
    )

    db.add(record)
    return record


@router.post("/time-in-selfie", response_model=AttendanceResponse)
def time_in_selfie(
    latitude: float = Form(...),
    longitude: float = Form(...),
    address: str = Form(...),
    photo: UploadFile = File(...),
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    require_role_or_module(
        roles=["admin", "superadmin", "motorpool"], module_key="hris.attendance"
    )(current_user=current_user, db=db)

    employee_id = current_user.employee_id

    if not employee_id:
        raise HTTPException(
            status_code=400,
            detail="User account is not linked to an employee.",
        )

    if not photo.content_type or not photo.content_type.startswith("image/"):
        raise HTTPException(status_code=400, detail="Photo must be an image file")

    employee = db.query(Employee).filter(Employee.id == employee_id).first()

    if not employee:
        raise HTTPException(status_code=404, detail="Employee not found")

    now = datetime.utcnow()
    today = datetime.now(ZoneInfo("Asia/Manila")).date()

    existing = (
        db.query(AttendanceRecord)
        .filter(
            AttendanceRecord.employee_id == employee_id,
            AttendanceRecord.attendance_date == today,
        )
        .first()
    )

    if existing and existing.check_in_time:
        raise HTTPException(
            status_code=400,
            detail="Employee already timed in today",
        )
    ensure_not_per_trip(db, employee)
    # Forgot to time out on an earlier day: file that first.
    ensure_no_missed_time_out(db, employee_id)

    record = existing or AttendanceRecord(
        employee_id=employee_id,
        attendance_date=today,
        status="Present",
        attendance_method="SELFIE",
        created_by_user_id=current_user.id,
    )

    record.check_in_time = now
    record.time_in_latitude = latitude
    record.time_in_longitude = longitude
    record.time_in_address = address

    outside, geofence_note, photo_label = check_attendance_geofence(
        db, latitude, longitude, employee_id
    )
    flag_side_for_geofence(record, "time_in", outside, geofence_note)
    start_attendance_review(db, record, "time_in")

    if not existing:
        db.add(record)
        db.flush()
    # Closes a missed time in alert (Late -> Delay, 2nd half -> Halfday).
    on_time_in(db, record)

    file_service = FileService()
    photo_url = file_service.upload(
        _watermark_timestamp(photo, photo_label, latitude, longitude),
        f"attendance/{record.id}/time-in",
    )

    db.add(
        FileModel(
            entity_type="attendance",
            entity_id=record.id,
            document_type="ATTENDANCE_TIME_IN",
            file_url=photo_url,
            uploaded_by=current_user.id,
        )
    )

    db.commit()
    db.refresh(record)

    record.time_in_photo_url = photo_url
    record.time_out_photo_url = None

    return record


@router.post("/time-out-selfie", response_model=AttendanceResponse)
def time_out_selfie(
    latitude: float = Form(...),
    longitude: float = Form(...),
    address: str = Form(...),
    photo: UploadFile = File(...),
    # Work accomplished (required when their head's unit ticks "Work
    # accomplished") and its photo/video proof (optional -- leaving it
    # out sends this time out to that head for review).
    work_accomplished: str | None = Form(None),
    proof: UploadFile | None = File(None),
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Mobile selfie time-out -- the counterpart of time_in_selfie():
    same access, geofence flag (outside = accepted but sent to review)
    and GPS/time watermark on the photo."""
    require_role_or_module(
        roles=["admin", "superadmin", "motorpool"], module_key="hris.attendance"
    )(current_user=current_user, db=db)

    employee_id = current_user.employee_id
    if not employee_id:
        raise HTTPException(
            status_code=400,
            detail="User account is not linked to an employee.",
        )

    if not photo.content_type or not photo.content_type.startswith("image/"):
        raise HTTPException(status_code=400, detail="Photo must be an image file")

    today = datetime.now(ZoneInfo("Asia/Manila")).date()
    record = (
        db.query(AttendanceRecord)
        .filter(
            AttendanceRecord.employee_id == employee_id,
            AttendanceRecord.attendance_date == today,
        )
        .first()
    )

    if not record or not record.check_in_time:
        raise HTTPException(status_code=400, detail="You haven't timed in today.")
    if record.check_out_time:
        raise HTTPException(status_code=400, detail="You already timed out today.")

    record.check_out_time = datetime.utcnow()
    record.time_out_latitude = latitude
    record.time_out_longitude = longitude
    record.time_out_address = address

    outside, geofence_note, photo_label = check_attendance_geofence(
        db, latitude, longitude, employee_id
    )
    flag_side_for_geofence(record, "time_out", outside, geofence_note)
    apply_short_duty(db, record)

    # Work accomplished (asked when their head's Org Chart unit ticks it).
    head_id, proof, missing_proof = check_work_report(
        db, record, employee_id, current_user, work_accomplished, proof
    )
    review_time_out(db, record, head_id, missing_proof)

    file_service = FileService()
    photo_url = file_service.upload(
        _watermark_timestamp(photo, photo_label, latitude, longitude),
        f"attendance/{record.id}/time-out",
    )
    save_work_proof(
        db, file_service, record, proof, photo_label, latitude, longitude, current_user.id
    )

    db.add(
        FileModel(
            entity_type="attendance",
            entity_id=record.id,
            document_type="ATTENDANCE_TIME_OUT",
            file_url=photo_url,
            uploaded_by=current_user.id,
        )
    )

    db.commit()
    db.refresh(record)

    time_in_photo = (
        db.query(FileModel.file_url)
        .filter(
            FileModel.entity_type == "attendance",
            FileModel.entity_id == record.id,
            FileModel.document_type == "ATTENDANCE_TIME_IN",
        )
        .scalar()
    )
    record.time_in_photo_url = time_in_photo
    record.time_out_photo_url = photo_url

    return record


def _trip_window(date_from: date | None, date_to: date | None):
    """UTC start_time bounds covering these Philippine dates, padded a
    day each side (trips are grouped by their PH date afterwards)."""
    lo = datetime.combine(date_from - timedelta(days=1), datetime.min.time()) if date_from else None
    hi = datetime.combine(date_to + timedelta(days=2), datetime.min.time()) if date_to else None
    return lo, hi


def sync_trip_attendance_records(
    db: Session, user_id: int, date_from: date | None = None, date_to: date | None = None
):
    """Present record for every driver / helper of a completed trip on the
    trip's (PH) day, if they have none. Only the dates being viewed when a
    range is given. Batched: a few queries in all, not several per trip."""
    valid_statuses = ["COMPLETED", "completed", "APPROVED", "approved"]
    lo, hi = _trip_window(date_from, date_to)

    trips_q = (
        db.query(Trip.id, Trip.start_time, User.employee_id)
        .outerjoin(User, User.id == Trip.driver_id)
        .filter(
            Trip.status.in_(valid_statuses),
            Trip.driver_id.isnot(None),
            Trip.start_time.isnot(None),
        )
    )
    if lo is not None:
        trips_q = trips_q.filter(Trip.start_time >= lo)
    if hi is not None:
        trips_q = trips_q.filter(Trip.start_time < hi)
    trips = trips_q.all()
    if not trips:
        return

    helpers_by_trip = defaultdict(list)
    trip_ids = [t.id for t in trips]
    for chunk_start in range(0, len(trip_ids), 1000):
        chunk = trip_ids[chunk_start:chunk_start + 1000]
        for trip_id, helper_id in db.query(TripHelper.trip_id, TripHelper.helper_id).filter(
            TripHelper.trip_id.in_(chunk)
        ):
            helpers_by_trip[trip_id].append(helper_id)

    # (employee, day, check-in) wanted, in trip order (first trip wins).
    wanted = []
    for trip_id, start_time, driver_employee_id in trips:
        trip_date = utc_to_ph_date(start_time)
        if trip_date is None:
            continue
        if date_from and trip_date < date_from or date_to and trip_date > date_to:
            continue
        if driver_employee_id:
            wanted.append((driver_employee_id, trip_date, start_time))
        for helper_id in helpers_by_trip.get(trip_id, []):
            wanted.append((helper_id, trip_date, start_time))
    if not wanted:
        return

    days = [w[1] for w in wanted]
    employee_ids = {w[0] for w in wanted}
    existing = set(
        db.query(AttendanceRecord.employee_id, AttendanceRecord.attendance_date)
        .filter(
            AttendanceRecord.attendance_date >= min(days),
            AttendanceRecord.attendance_date <= max(days),
            AttendanceRecord.employee_id.in_(employee_ids),
        )
        .all()
    )

    created_count = 0
    for employee_id, trip_date, start_time in wanted:
        if (employee_id, trip_date) in existing:
            continue
        existing.add((employee_id, trip_date))
        db.add(
            AttendanceRecord(
                employee_id=employee_id,
                status="Present",
                attendance_date=trip_date,
                check_in_time=start_time,
                created_by_user_id=user_id,
            )
        )
        created_count += 1

    if created_count > 0:
        db.commit()


@router.get("/today")
def get_my_attendance_today(
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    if not current_user.employee_id:
        raise HTTPException(
            status_code=400,
            detail="User account is not linked to an employee.",
        )

    today = datetime.now(ZoneInfo("Asia/Manila")).date()

    record = (
        db.query(AttendanceRecord)
        .filter(
            AttendanceRecord.employee_id == current_user.employee_id,
            AttendanceRecord.attendance_date == today,
        )
        .first()
    )

    # Whether time out asks for work accomplished + photo/video.
    head_id = work_report_head(db, current_user.employee_id, current_user)
    head = db.query(User).filter(User.id == head_id).first() if head_id else None
    work_report = {
        "work_report_required": bool(head_id),
        "work_report_head": display_name(head) if head else None,
    }

    # Forgot to time out on an earlier day -> asked before time in.
    work_report["missed_time_out"] = missed_payload(
        find_missed_time_out(db, current_user.employee_id)
    )
    work_report["missed_time_outs"] = missed_list_payload(db, current_user.employee_id)

    if not record:
        return {
            "has_record": False,
            "check_in_time": None,
            "check_out_time": None,
            "status": None,
            **work_report,
        }

    return {
        **work_report,
        "work_accomplished": record.work_accomplished,
        "has_record": True,
        "id": record.id,
        "attendance_date": str(record.attendance_date),
        "check_in_time": format_attendance_time_only(record.check_in_time),
        "check_out_time": format_attendance_time_only(record.check_out_time),
        "status": record.status,
        "time_in_latitude": record.time_in_latitude,
        "time_in_longitude": record.time_in_longitude,
        "time_in_address": record.time_in_address,
        "time_in_outside_geofence": record.time_in_outside_geofence,
        "time_out_outside_geofence": record.time_out_outside_geofence,
    }


@router.get("/my-cutoffs")
def get_my_cutoffs(
    count: int = 12,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """The logged-in employee's payroll cutoffs (their department's rule
    on Payroll Cutoffs), current first, going back `count` periods -- for
    the "My Attendance Records" cutoff dropdown."""
    from app.services.payroll_cutoffs import employee_cutoff

    employee = (
        db.query(Employee).filter(Employee.id == current_user.employee_id).first()
        if current_user.employee_id
        else None
    )
    if not employee:
        return []
    today = datetime.now(ZoneInfo("Asia/Manila")).date()
    periods = []
    day = today
    for i in range(max(1, min(count, 36))):
        start, end = employee_cutoff(db, employee, day)
        same_year = start.year == end.year
        label = (
            f"{start:%b %d} – {end:%b %d, %Y}"
            if same_year
            else f"{start:%b %d, %Y} – {end:%b %d, %Y}"
        )
        periods.append(
            {
                "start": start.isoformat(),
                "end": end.isoformat(),
                "label": label,
                "is_current": i == 0,
            }
        )
        day = start - timedelta(days=1)
    return periods


@router.get("/my-history")
def get_my_attendance_history(
    month: str | None = None,
    # A cutoff (or any range) instead of a month: "YYYY-MM-DD".
    start: date | None = None,
    end: date | None = None,
    limit: int = 60,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Attendance history for the logged-in user's own employee record.

    `start`/`end` (a payroll cutoff) win over `month` ("YYYY-MM"), which
    defaults to the current PH-timezone month when neither is given.
    """
    if not current_user.employee_id:
        raise HTTPException(
            status_code=400,
            detail="User account is not linked to an employee.",
        )

    if start and end:
        if end < start or (end - start).days > 62:
            raise HTTPException(status_code=400, detail="Pick a range of 62 days or fewer.")
        period_start, period_end = start, end + timedelta(days=1)
    elif month:
        try:
            year_str, month_str = month.split("-")
            period_start = date(int(year_str), int(month_str), 1)
        except (ValueError, AttributeError):
            raise HTTPException(status_code=400, detail="Invalid month format, expected YYYY-MM.")
    else:
        period_start = datetime.now(ZoneInfo("Asia/Manila")).date().replace(day=1)

    if not (start and end):
        if period_start.month == 12:
            period_end = date(period_start.year + 1, 1, 1)
        else:
            period_end = date(period_start.year, period_start.month + 1, 1)

    records = (
        db.query(AttendanceRecord)
        .filter(
            AttendanceRecord.employee_id == current_user.employee_id,
            AttendanceRecord.attendance_date >= period_start,
            AttendanceRecord.attendance_date < period_end,
        )
        .order_by(AttendanceRecord.attendance_date.desc())
        .limit(limit)
        .all()
    )

    # Their own time in / out selfies (the eye icon on My Attendance).
    photos = {}
    if records:
        for photo in (
            db.query(FileModel)
            .filter(
                FileModel.entity_type == "attendance",
                FileModel.entity_id.in_([r.id for r in records]),
                FileModel.document_type.in_(["ATTENDANCE_TIME_IN", "ATTENDANCE_TIME_OUT"]),
            )
            .order_by(FileModel.id.asc())
            .all()
        ):
            photos[(photo.entity_id, photo.document_type)] = photo.file_url

    return [
        {
            "id": record.id,
            "attendance_date": str(record.attendance_date),
            "check_in_time": format_attendance_time_only(record.check_in_time),
            "check_out_time": format_attendance_time_only(record.check_out_time),
            "status": record.status,
            "remarks": record.remarks,
            "time_in_photo_url": photos.get((record.id, "ATTENDANCE_TIME_IN")),
            "time_out_photo_url": photos.get((record.id, "ATTENDANCE_TIME_OUT")),
        }
        for record in records
    ]


@router.post("/", response_model=AttendanceResponse)
def mark_attendance(
    attendance_in: AttendanceCreate,
    background_tasks: BackgroundTasks,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    # Entering attendance by hand: same people who can edit it.
    if not has_editable_grant(
        db, current_user, ["hris.attendance_list_view", "hris.attendance_grid_view"]
    ):
        raise HTTPException(
            status_code=403,
            detail="You don't have edit access to attendance records.",
        )

    employee = db.query(Employee).filter_by(id=attendance_in.employee_id).first()

    if not employee:
        raise HTTPException(status_code=404, detail="Employee not found")
    ensure_in_team(db, current_user, employee.id)
    ensure_unlocked(db, employee.id, attendance_in.attendance_date, "attendance")

    today = datetime.now(ZoneInfo("Asia/Manila")).date()

    if attendance_in.attendance_date > today:
        raise HTTPException(
            status_code=403,
            detail="Cannot record attendance for future dates.",
        )

    record = create_attendance_record(
        db=db,
        employee_id=employee.id,
        status=attendance_in.status,
        remarks=attendance_in.remarks,
        user_id=current_user.id,
        attendance_date=attendance_in.attendance_date,
    )

    if not record:
        raise HTTPException(
            status_code=400,
            detail="Attendance already recorded for this date.",
        )

    db.flush()
    log_adjustment(
        db, record, "created", None, f"Entered manually ({attendance_in.status})", current_user
    )
    notify_status_change(
        db, background_tasks, current_user, employee.id, attendance_in.attendance_date,
        None, attendance_in.status, attendance_in.remarks,
    )
    db.commit()
    db.refresh(record)

    return record


@router.post("/bulk-mixed/")
def bulk_mixed_attendance(
    attendance_in: BulkAttendanceMixed,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    employee_ids = [att.employee_id for att in attendance_in.attendances]

    employees = (
        db.query(Employee)
        .filter(Employee.id.in_(employee_ids), Employee.is_active == 1)
        .all()
    )

    if not employees:
        raise HTTPException(status_code=404, detail="No valid employees found")

    valid_employee_ids = {emp.id for emp in employees}
    today = datetime.now(ZoneInfo("Asia/Manila")).date()

    saved_records = []
    skipped_employee_ids = []

    for att in attendance_in.attendances:
        if att.employee_id not in valid_employee_ids:
            continue
        # Not your own attendance (superadmin excepted).
        if (
            current_user.employee_id == att.employee_id
            and not _is_superadmin_user(current_user)
        ):
            skipped_employee_ids.append(att.employee_id)
            continue

        record = create_attendance_record(
            db=db,
            employee_id=att.employee_id,
            status=att.status,
            remarks=getattr(att, "remarks", None),
            user_id=current_user.id,
            attendance_date=today,
        )

        if record:
            saved_records.append(record)
        else:
            skipped_employee_ids.append(att.employee_id)

    if not saved_records:
        raise HTTPException(
            status_code=400,
            detail="All selected employees already have attendance for today.",
        )

    db.commit()

    for record in saved_records:
        db.refresh(record)

    return {
        "saved_count": len(saved_records),
        "skipped_count": len(skipped_employee_ids),
        "skipped_employee_ids": skipped_employee_ids,
    }


@router.get("/list")
def get_attendance_records(
    skip: int = 0,
    limit: int = 5000,
    department: str | None = None,
    attendance_date: date | None = None,
    # Callers that don't render photos (e.g. PayrollList, which only
    # needs hours/status/trip data) can skip these two batch queries and
    # the profile/time-in/time-out URL fields entirely by passing false.
    include_photos: bool = True,
    # "all" = everyone, for the Payroll page -- only honoured for people
    # with payroll access; an org chart head otherwise sees their team.
    scope: str | None = None,
    # A date range (Payroll: the cutoff) -- only those days, and no 5000
    # newest-records cap cutting off an older cutoff.
    date_from: date | None = None,
    date_to: date | None = None,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    # Only the days asked for (the whole attendance date range otherwise).
    sync_trip_attendance_records(
        db, current_user.id,
        date_from or attendance_date, date_to or attendance_date,
    )

    payroll_view = scope == "all" and can_view_all_payroll(db, current_user)
    team = None if payroll_view else team_scope(db, current_user)
    if team is None and scope == "all":
        # Payroll limited to some payroll groups: only their employees.
        from app.services.payroll_scope import allowed_employee_ids

        payroll_ids = allowed_employee_ids(db, current_user)
        if payroll_ids is not None:
            team = {"employee_ids": sorted(payroll_ids), "unit_names": []}
    if team is None and not payroll_view and not _can_view_all_attendance(db, current_user):
        # Not an org chart head and no Attendance access: only their own.
        team = {
            "employee_ids": [current_user.employee_id] if current_user.employee_id else [],
            "unit_names": [],
        }

    # ---------------------------------------
    # ATTENDANCE QUERY
    # ---------------------------------------

    query = (
        db.query(AttendanceRecord)
        .join(Employee, Employee.id == AttendanceRecord.employee_id)
    )

    if department and department.lower() != "all":
        query = query.filter(Employee.department == department)

    if attendance_date:
        query = query.filter(
            AttendanceRecord.attendance_date == attendance_date
        )
    if date_from:
        query = query.filter(AttendanceRecord.attendance_date >= date_from)
    if date_to:
        query = query.filter(AttendanceRecord.attendance_date <= date_to)
    if date_from and date_to:
        limit = max(limit, 50000)

    if team is not None:
        query = query.filter(
            AttendanceRecord.employee_id.in_(team["employee_ids"] or [0])
        )

    records = (
        query
        .order_by(AttendanceRecord.attendance_date.desc())
        .offset(skip)
        .limit(limit)
        .all()
    )

    # ---------------------------------------
    # ACTIVE EMPLOYEE COUNT
    # ADMIN + motorpool
    #
    # This count is independent of:
    # - selected attendance date
    # - attendance department filter
    # ---------------------------------------

    admin_count = (
        db.query(func.count(Employee.id))
        .filter(
            Employee.is_active == 1,
            Employee.department == "Admin",
        )
        .scalar()
        or 0
    )

    motorpool_count = (
        db.query(func.count(Employee.id))
        .filter(
            Employee.is_active == 1,
            Employee.department == "Motorpool",
        )
        .scalar()
        or 0
    )

    active_employee_count = admin_count + motorpool_count

    # ---------------------------------------
    # DEBUG LOG
    # ---------------------------------------


    # ---------------------------------------
    # EMPLOYEE DATA
    # ---------------------------------------

    employee_ids = list({record.employee_id for record in records})

    employees = (
        db.query(Employee)
        .filter(Employee.id.in_(employee_ids))
        .all()
    )

    employee_map = {
        employee.id: employee
        for employee in employees
    }

    valid_statuses = [
        "COMPLETED",
        "completed",
        "APPROVED",
        "approved",
    ]

    # ---------------------------------------
    # BATCH LOOKUPS
    #
    # The previous version of this endpoint issued 5 extra queries PER
    # ATTENDANCE RECORD returned (profile photo, driver trips, helper
    # trips, time-in photo, time-out photo) - for a 5000-record page
    # that is up to 25,000 additional round trips, two of which also
    # ran a non-sargable date/timezone SQL function per row against the
    # trips table, forcing a full scan each time. Everything below is
    # fetched once for the whole page and matched up in memory instead,
    # which is what made this endpoint (and PayrollList, its main
    # consumer) slow to load.
    # ---------------------------------------

    record_ids = [record.id for record in records]

    # Hand-edits per record (audit trail), oldest first.
    adjustments_map: dict[int, list] = {}
    if record_ids:
        for adj in (
            db.query(AttendanceAdjustment)
            .options(joinedload(AttendanceAdjustment.changed_by).joinedload(User.employee))
            .filter(AttendanceAdjustment.attendance_id.in_(record_ids))
            .order_by(AttendanceAdjustment.changed_at.asc(), AttendanceAdjustment.id.asc())
        ):
            adjustments_map.setdefault(adj.attendance_id, []).append(
                {
                    "field": adj.field,
                    "old_value": adj.old_value,
                    "new_value": adj.new_value,
                    "reason": adj.reason,
                    "changed_by": display_name(adj.changed_by) if adj.changed_by else None,
                    "changed_at": _ph_stamp(adj.changed_at),
                }
            )

    # --- Profile photos (one lookup for every employee on the page) ---
    profile_photo_map = {}

    if include_photos and employee_ids:
        for photo in (
            db.query(FileModel)
            .filter(
                FileModel.entity_type == "employee",
                FileModel.entity_id.in_(employee_ids),
                FileModel.document_type == "PROFILE_IMAGE",
            )
            .all()
        ):
            profile_photo_map[photo.entity_id] = photo.file_url

    # --- Attendance time-in/time-out photos, keyed by record + type ---
    attendance_photo_map = {}

    if include_photos and record_ids:
        for photo in (
            db.query(FileModel)
            .filter(
                FileModel.entity_type == "attendance",
                FileModel.entity_id.in_(record_ids),
                FileModel.document_type.in_(
                    ["ATTENDANCE_TIME_IN", "ATTENDANCE_TIME_OUT", "WORK_PROOF"]
                ),
            )
            .all()
        ):
            attendance_photo_map[(photo.entity_id, photo.document_type)] = (
                photo.file_url
            )

    # --- Driver + helper trips for every employee on the page, grouped
    #     by (employee_id, Philippine attendance date) so each record
    #     below can look its trips up in memory instead of querying
    #     the trips table again. ---
    trips_by_employee_date = defaultdict(list)
    crew_role_by_trip = {}
    seen_trip_ids_by_key = defaultdict(set)
    # Route rides (assigned on a completed trip, or manual) per
    # (employee_id, date): paid the Route Ride rate.
    route_ride_tickets = defaultdict(list)
    rate_rules = load_rules(db)
    carry_rows = load_carry_rates(db)

    # Only trips around the days shown (all of them without a range).
    lo, hi = _trip_window(date_from or attendance_date, date_to or attendance_date)
    trip_window = [
        c for c in (
            Trip.start_time >= lo if lo is not None else None,
            Trip.start_time < hi if hi is not None else None,
        ) if c is not None
    ]

    if employee_ids:
        driver_trips = (
            db.query(Trip, User.employee_id)
            .join(User, User.id == Trip.driver_id)
            .options(
                joinedload(Trip.vehicle_unit),
                joinedload(Trip.trip_rate_profile),
                joinedload(Trip.destination_store),
                joinedload(Trip.origin_store),
            )
            .filter(
                User.employee_id.in_(employee_ids),
                Trip.status.in_(valid_statuses),
                *trip_window,
            )
            .all()
        )

        helper_trips = (
            db.query(Trip, TripHelper.helper_id)
            .join(TripHelper, TripHelper.trip_id == Trip.id)
            .options(
                joinedload(Trip.vehicle_unit),
                joinedload(Trip.trip_rate_profile),
                joinedload(Trip.destination_store),
                joinedload(Trip.origin_store),
            )
            .filter(
                TripHelper.helper_id.in_(employee_ids),
                Trip.status.in_(valid_statuses),
                *trip_window,
            )
            .all()
        )

        # Trips carrying a shipment blocked from payroll (Payroll ->
        # Blocked shipments) aren't paid -- driver, helpers or route rider.
        from app.services.blocked_shipments import blocked_trip_ids

        blocked_trips = blocked_trip_ids(db)

        for ride, rider_employee_id in (
            db.query(RouteRide, User.employee_id)
            .join(User, User.id == RouteRide.rider_user_id)
            .options(
                joinedload(RouteRide.trip).joinedload(Trip.vehicle_unit),
                joinedload(RouteRide.trip).joinedload(Trip.trip_rate_profile),
                joinedload(RouteRide.trip_rate_profile),
            )
            .filter(User.employee_id.in_(employee_ids))
            .all()
        ):
            if ride.trip is not None:
                if ride.trip_id in blocked_trips:
                    continue
                ride_status = getattr(ride.trip.status, "value", ride.trip.status)
                if ride_status not in valid_statuses:
                    continue
            day = ride_day(ride)
            if day is None:
                continue
            trip = ride.trip
            rates = ride_rates(ride, rate_rules)
            # One ticket per ride: payroll pays each like a driver trip
            # (1st / Next of the day, together with their own trips).
            for index in range(ride.quantity or 1):
                route_ride_tickets[(rider_employee_id, day)].append(
                    {
                        "trip_id": f"rr-{ride.id}-{index + 1}",
                        "role": "route_rider",
                        "route_ride_id": ride.id,
                        "source": ride.source,
                        "ticket_no": (
                            trip.ticket_no if trip else f"Route ride (manual) x{ride.quantity or 1}"
                        ),
                        "vehicle_unit_id": trip.vehicle_unit_id if trip else None,
                        "vehicle_unit": trip.vehicle_unit.unit_code if trip and trip.vehicle_unit else None,
                        "plate_number": trip.vehicle_unit.plate_number if trip and trip.vehicle_unit else None,
                        "trip_rate_profile": (
                            (trip.trip_rate_profile.profile_name if trip and trip.trip_rate_profile else None)
                            or (ride.trip_rate_profile.profile_name if ride.trip_rate_profile else None)
                        ),
                        "driver_first_trip_rate": rates["first"],
                        "driver_next_trip_rate": rates["next"],
                        # Typed amount per ride (manual): paid as is.
                        "route_ride_amount": rates["fixed"],
                        "helper_first_trip_rate": 0,
                        "helper_next_trip_rate": 0,
                        "status": getattr(trip.status, "value", trip.status) if trip else "MANUAL",
                        "start_time": trip.start_time.isoformat() if trip and trip.start_time else None,
                        "end_time": trip.end_time.isoformat() if trip and trip.end_time else None,
                    }
                )

        for (trip, trip_employee_id), crew_role in [
            (row, "driver") for row in driver_trips
        ] + [(row, "helper") for row in helper_trips]:
            if trip.id in blocked_trips:
                continue

            trip_date = utc_to_ph_date(trip.start_time)

            if trip_date is None:
                continue

            key = (trip_employee_id, trip_date)

            if trip.id in seen_trip_ids_by_key[key]:
                continue

            seen_trip_ids_by_key[key].add(trip.id)
            trips_by_employee_date[key].append(trip)
            # Their role on this trip -- a relief driver (helper who can
            # drive) is paid the driver rate on the trips they drive.
            crew_role_by_trip[(trip_employee_id, trip.id)] = crew_role

        # Payroll pays the 1st / next trip of the day in this order (and a
        # "carry next rate" category goes by the first one): start time.
        for day_trips in trips_by_employee_date.values():
            day_trips.sort(key=lambda t: (t.start_time, t.id))

    response = []

    # ---------------------------------------
    # BUILD ATTENDANCE RESPONSE
    # ---------------------------------------

    for record in records:
        employee = employee_map.get(record.employee_id)

        employee_name = "Unknown Employee"
        employee_department = None

        if employee:
            employee_name = " ".join(
                filter(
                    None,
                    [
                        employee.first_name,
                        getattr(employee, "middle_name", None),
                        employee.last_name,
                        getattr(employee, "suffix", None),
                    ],
                )
            )

            employee_department = employee.department

        # ---------------------------------------
        # BUILD TRIP TICKETS
        # ---------------------------------------

        trip_tickets = []

        for trip in trips_by_employee_date.get(
            (record.employee_id, record.attendance_date), []
        ):
            trip_rates_now = resolve_trip_rates(trip, record.attendance_date, rate_rules)
            carries = bool(trip.trip_rate_profile and trip.trip_rate_profile.carry_next_rate)
            trip_tickets.append(
                {
                    "trip_id": trip.id,
                    "ticket_no": trip.ticket_no,
                    # "driver" / "helper": this employee's role on the trip.
                    "role": crew_role_by_trip.get((record.employee_id, trip.id)),
                    "vehicle_unit_id": trip.vehicle_unit_id,

                    "vehicle_unit": (
                        trip.vehicle_unit.unit_code
                        if trip.vehicle_unit
                        else None
                    ),

                    "plate_number": (
                        trip.vehicle_unit.plate_number
                        if trip.vehicle_unit
                        else None
                    ),

                    "trip_rate_profile_id": trip.trip_rate_profile_id,

                    "trip_rate_profile": category_label(trip),

                    # Vehicle type, and whether its trips get their own
                    # payslip rows by lane (Vehicle Types tick, e.g. 10WV).
                    "truck_type": (
                        trip.vehicle_unit.truck_type.name
                        if trip.vehicle_unit and trip.vehicle_unit.truck_type
                        else None
                    ),
                    "payslip_by_lane": bool(
                        trip.vehicle_unit
                        and trip.vehicle_unit.truck_type
                        and trip.vehicle_unit.truck_type.payslip_by_lane
                    ),
                    "origin_name": trip.origin_store.name if trip.origin_store else None,
                    "destination_name": (
                        trip.destination_store.name if trip.destination_store else None
                    ),

                    # Rates with truck type / lane / effective date rules
                    # applied (app/services/trip_rates.py).
                    **trip_rates_now,

                    "helper_count": (
                        trip.trip_rate_profile.helper_count
                        if trip.trip_rate_profile
                        else 0
                    ),

                    # First trip of the day in this category: the person's
                    # succeeding trips that day pay its next rate (payroll).
                    "carry_next_rate": carries,
                    # ...and what each succeeding category pays then (set on
                    # the category); one not listed pays this trip's next.
                    "carry_rates": (
                        carry_rates_for(
                            trip.trip_rate_profile_id, record.attendance_date, carry_rows, trip_rates_now
                        )
                        if carries
                        else {}
                    ),

                    "status": (
                        trip.status.value
                        if hasattr(trip.status, "value")
                        else trip.status
                    ),

                    "start_time": (
                        trip.start_time.isoformat()
                        if trip.start_time
                        else None
                    ),

                    "end_time": (
                        trip.end_time.isoformat()
                        if trip.end_time
                        else None
                    ),
                }
            )

        trip_tickets.extend(
            route_ride_tickets.get((record.employee_id, record.attendance_date), [])
        )

        total_count = len(trip_tickets)

        # ---------------------------------------
        # BUILD RESPONSE
        # ---------------------------------------

        response.append(
            {
                "id": record.id,
                "employee_id": record.employee_id,
                "employee_name": employee_name,
                "employee_department": employee_department,
                "department": employee_department,

                "profile_photo_url": profile_photo_map.get(record.employee_id),

                "attendance_date": (
                    str(record.attendance_date)
                    if record.attendance_date
                    else None
                ),

                "check_in_time": format_attendance_time_only(
                    record.check_in_time
                ),

                "check_out_time": format_attendance_time_only(
                    record.check_out_time
                ),

                "check_in_time_raw": (
                    record.check_in_time.isoformat()
                    if record.check_in_time
                    else None
                ),

                "check_out_time_raw": (
                    record.check_out_time.isoformat()
                    if record.check_out_time
                    else None
                ),

                "time_in_latitude": record.time_in_latitude,
                "time_in_longitude": record.time_in_longitude,
                "time_in_address": record.time_in_address,

                "time_out_latitude": record.time_out_latitude,
                "time_out_longitude": record.time_out_longitude,
                "time_out_address": record.time_out_address,

                "time_in_photo_url": attendance_photo_map.get(
                    (record.id, "ATTENDANCE_TIME_IN")
                ),

                "time_out_photo_url": attendance_photo_map.get(
                    (record.id, "ATTENDANCE_TIME_OUT")
                ),

                "work_accomplished": record.work_accomplished,
                "work_proof_missing": record.work_proof_missing,
                "work_proof_url": attendance_photo_map.get(
                    (record.id, "WORK_PROOF")
                ),

                "time_in_face_match_score": record.time_in_face_match_score,
                "time_in_face_review_status": record.time_in_face_review_status,
                "time_in_face_review_reason": record.time_in_face_review_reason,
                "time_in_face_checked_at": record.time_in_face_checked_at,

                "time_out_face_match_score": record.time_out_face_match_score,
                "time_out_face_review_status": record.time_out_face_review_status,
                "time_out_face_review_reason": record.time_out_face_review_reason,
                "time_out_face_checked_at": record.time_out_face_checked_at,

                "time_in_outside_geofence": record.time_in_outside_geofence,
                "time_in_geofence_note": record.time_in_geofence_note,
                "time_out_outside_geofence": record.time_out_outside_geofence,
                "time_out_geofence_note": record.time_out_geofence_note,
                "time_in_review": (
                    describe_chain(
                        db,
                        record.time_in_review_chain,
                        record.time_in_review_step,
                        record.time_in_review_log,
                        record.time_in_face_review_status
                        not in REVIEW_PENDING_STATUSES,
                    )
                    if record.time_in_review_chain
                    else None
                ),
                "time_out_review": (
                    describe_chain(
                        db,
                        record.time_out_review_chain,
                        record.time_out_review_step,
                        record.time_out_review_log,
                        record.time_out_face_review_status
                        not in REVIEW_PENDING_STATUSES,
                    )
                    if record.time_out_review_chain
                    else None
                ),

                # Kept for any caller still reading the old singular
                # fields -- mirrors time-in, which is what these always
                # represented before time-out got its own review.
                "face_match_score": record.time_in_face_match_score,
                "face_review_status": record.time_in_face_review_status,
                "face_review_reason": record.time_in_face_review_reason,
                "face_checked_at": record.time_in_face_checked_at,
                "reviewed_by_user_id": record.reviewed_by_user_id,
                "reviewed_at": record.reviewed_at,
                "attendance_method": record.attendance_method,
                "status": record.status,
                "remarks": record.remarks,
                "created_by_user_id": record.created_by_user_id,
                # Audit trail of hand-edits (empty when never adjusted).
                "adjustments": adjustments_map.get(record.id, []),

                "completed_trips": total_count,
                "trip_tickets": trip_tickets,
            }
        )

    # ---------------------------------------
    # RETURN ATTENDANCE + EMPLOYEE COUNTS
    # ---------------------------------------

    return {
        "records": response,
        "admin_count": admin_count,
        "motorpool_count": motorpool_count,
        "active_employee_count": active_employee_count,
        # Set when the viewer is an org chart head: only these employees
        # (their team) are included / should be shown.
        "team_employee_ids": sorted(team["employee_ids"]) if team else None,
        "team_units": team["unit_names"] if team else None,
        # The viewer's own record can't be edited by them (superadmin
        # excepted) -- the grid hides the edit controls on it.
        "my_employee_id": None if _is_superadmin_user(current_user) else current_user.employee_id,
    }


@router.patch("/update", response_model=AttendanceResponse)
def update_attendance(
    attendance_in: AttendanceUpdate,
    background_tasks: BackgroundTasks,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    today = datetime.now(ZoneInfo("Asia/Manila")).date()

    # Superadmin, or someone granted an Attendance view with "Can edit:
    # Yes" (Org Chart -> What they can access).
    if not has_editable_grant(db, current_user, ["hris.attendance_list_view", "hris.attendance_grid_view"]):
        raise HTTPException(
            status_code=403,
            detail="You don't have edit access to attendance records.",
        )

    if attendance_in.attendance_date > today:
        raise HTTPException(
            status_code=403,
            detail="Only past attendance can be edited.",
        )

    record = (
        db.query(AttendanceRecord)
        .filter(
            AttendanceRecord.employee_id == attendance_in.employee_id,
            AttendanceRecord.attendance_date == attendance_in.attendance_date,
        )
        .first()
    )

    if not record:
        raise HTTPException(status_code=404, detail="Attendance record not found")
    ensure_in_team(db, current_user, record.employee_id)
    ensure_unlocked(db, record.employee_id, record.attendance_date, "attendance")

    # Timed in = they worked that day: only a superadmin changes the status.
    # Heads set a status for people with no time in (e.g. Absent).
    if (
        record.check_in_time is not None
        and record.status != attendance_in.status
        and not _is_superadmin_user(current_user)
    ):
        raise HTTPException(
            status_code=403,
            detail="This person timed in, so the status can't be changed. Wrong time? File a Time Correction.",
        )

    if (
        record.status == attendance_in.status
        and record.remarks == attendance_in.remarks
    ):
        raise HTTPException(
            status_code=400,
            detail="Attendance status and remarks are already the same.",
        )

    log_adjustment(db, record, "status", record.status, attendance_in.status, current_user, attendance_in.reason)
    log_adjustment(db, record, "remarks", record.remarks, attendance_in.remarks, current_user, attendance_in.reason)
    old_status = record.status
    record.status = attendance_in.status
    record.remarks = attendance_in.remarks

    notify_status_change(
        db, background_tasks, current_user, record.employee_id, record.attendance_date,
        old_status, attendance_in.status, attendance_in.reason or attendance_in.remarks,
    )
    db.commit()
    db.refresh(record)

    return record


# =========================
# STATUS CHANGE NOTICES -- a non-superadmin set someone's attendance
# status (e.g. marked Absent with remarks): every superadmin gets a bell
# notice (NULL recipient = all superadmins) and an email.
# =========================
STATUS_CHANGE_TYPE = "ATTENDANCE_STATUS_CHANGED"


def notify_status_change(
    db: Session,
    background_tasks: BackgroundTasks,
    actor: User,
    employee_id: int,
    day: date,
    old_status: str | None,
    new_status: str | None,
    remarks: str | None,
):
    if _is_superadmin_user(actor) or (old_status or "") == (new_status or ""):
        return
    from app.models.notification import Notification
    from app.services.email_service import send_email

    employee = db.get(Employee, employee_id)
    who = display_name(actor) or actor.username
    whose = (
        f"{employee.first_name or ''} {employee.last_name or ''}".strip()
        if employee
        else f"employee #{employee_id}"
    )
    message = (
        f"{who} set {whose}'s attendance on {day:%b %d, %Y} to {new_status} "
        f"(was: {old_status or 'no record'})."
        + (f" Remarks: {remarks.strip()}" if remarks and remarks.strip() else "")
    )
    db.add(
        Notification(
            type=STATUS_CHANGE_TYPE,
            ref_id=employee_id,
            recipient_user_id=None,
            message=message[:255],
            status="PENDING",
            created_at=datetime.utcnow(),
        )
    )
    emails = [
        u.email
        for u in db.query(User).filter(User.is_active.is_(True))
        if _is_superadmin_user(u) and u.email
    ]
    html = (
        "<p>An attendance status was changed by someone other than a superadmin.</p>"
        f"<p>{message}</p>"
        "<p>See Attendance &rarr; Grid View, or the bell in the portal.</p>"
    )
    for to in emails:
        background_tasks.add_task(send_email, to, f"Attendance changed: {whose} ({day:%b %d})", html)


def _status_alert_query(db: Session, user: User):
    from app.models.notification import Notification

    if not _is_superadmin_user(user):
        return None
    return db.query(Notification).filter(
        Notification.type == STATUS_CHANGE_TYPE,
        Notification.status == "PENDING",
        or_(Notification.recipient_user_id.is_(None), Notification.recipient_user_id == user.id),
    )


@router.get("/status-change-alerts")
def get_status_change_alerts(
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    query = _status_alert_query(db, current_user)
    if query is None:
        return []
    from app.models.notification import Notification

    return [
        {
            "id": n.id,
            "message": n.message,
            "employee_id": n.ref_id,
            "created_at": utc_to_ph(n.created_at).strftime("%b %d, %Y %I:%M %p")
            if n.created_at
            else None,
        }
        for n in query.order_by(Notification.created_at.desc()).limit(100)
    ]


@router.post("/status-change-alerts/{notification_id}/acknowledge")
def acknowledge_status_change_alert(
    notification_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    query = _status_alert_query(db, current_user)
    from app.models.notification import Notification

    notice = query.filter(Notification.id == notification_id).first() if query is not None else None
    if not notice:
        raise HTTPException(status_code=404, detail="Alert not found.")
    notice.status = "ACKNOWLEDGED"
    notice.reviewed_by_admin_id = current_user.id
    notice.reviewed_at = datetime.utcnow()
    db.commit()
    return {"message": "Acknowledged."}


@router.get("/kiosk/status/{employee_id}")
def get_kiosk_attendance_status(
    employee_id: int,
    db: Session = Depends(get_db),
):
    logger.info("KIOSK STATUS ENDPOINT HIT")
    logger.info(f"EMPLOYEE ID RECEIVED: {employee_id}")

    employee = (
        db.query(Employee)
        .filter(Employee.id == employee_id, Employee.is_active == 1)
        .first()
    )

    logger.info(f"EMPLOYEE RESULT: {employee}")

    if not employee:
        raise HTTPException(
            status_code=404,
            detail="Employee not found or inactive.",
        )

    today = datetime.now(ZoneInfo("Asia/Manila")).date()

    record = (
        db.query(AttendanceRecord)
        .filter(
            AttendanceRecord.employee_id == employee_id,
            AttendanceRecord.attendance_date == today,
        )
        .first()
    )

    logger.info(f"ATTENDANCE RECORD: {record}")

    if not (record and record.check_in_time):
        ensure_not_per_trip(db, employee)

    employee_name = " ".join(
        filter(
            None,
            [
                employee.first_name,
                getattr(employee, "middle_name", None),
                employee.last_name,
                getattr(employee, "suffix", None),
            ],
        )
    )

    if not record:
        return {
            "employee_id": employee.id,
            "employee_name": employee_name,
            "has_record": False,
            "has_timed_in": False,
            "has_timed_out": False,
            "time_in": None,
            "time_out": None,
            "next_action": "time_in",
            "message": "Ready for time in.",
            "missed_time_out": missed_payload(find_missed_time_out(db, employee.id)),
            "missed_time_outs": missed_list_payload(db, employee.id),
        }

    has_timed_in = record.check_in_time is not None
    has_timed_out = record.check_out_time is not None

    if has_timed_in and not has_timed_out:
        next_action = "time_out"
        message = "Employee already timed in. Ready for time out."
    elif has_timed_in and has_timed_out:
        next_action = "completed"
        message = "Attendance already completed for today."
    else:
        next_action = "time_in"
        message = "Ready for time in."

    kiosk_user = db.query(User).filter(User.employee_id == employee.id).first()
    head_id = work_report_head(db, employee.id, kiosk_user)
    head = db.query(User).filter(User.id == head_id).first() if head_id else None

    return {
        "employee_id": employee.id,
        "employee_name": employee_name,
        # Time out asks for work accomplished + photo/video (Org Chart).
        "work_report_required": bool(head_id),
        "work_report_head": display_name(head) if head else None,
        "has_record": True,
        "has_timed_in": has_timed_in,
        "has_timed_out": has_timed_out,
        "time_in": format_attendance_time_only(record.check_in_time),
        "time_out": format_attendance_time_only(record.check_out_time),
        "next_action": next_action,
        "message": message,
        "missed_time_out": (
            missed_payload(find_missed_time_out(db, employee.id))
            if next_action == "time_in"
            else None
        ),
        "missed_time_outs": (
            missed_list_payload(db, employee.id) if next_action == "time_in" else []
        ),
    }


@router.post("/kiosk/selfie")
def kiosk_selfie_attendance(
    employee_id: int = Form(...),
    action: str = Form(...),
    latitude: float = Form(...),
    longitude: float = Form(...),
    address: str = Form(...),
    photo: UploadFile = File(...),
    # Time out only: work accomplished + optional photo/video proof.
    work_accomplished: str | None = Form(None),
    proof: UploadFile | None = File(None),
    db: Session = Depends(get_db),
):
    logger.info("KIOSK SELFIE ENDPOINT HIT")
    logger.info(f"EMPLOYEE ID: {employee_id}")
    logger.info(f"ACTION: {action}")
    logger.info(f"LATITUDE: {latitude}")
    logger.info(f"LONGITUDE: {longitude}")
    logger.info(f"ADDRESS: {address}")
    logger.info(f"PHOTO NAME: {photo.filename}")
    logger.info(f"PHOTO TYPE: {photo.content_type}")

    if action not in ["time_in", "time_out"]:
        raise HTTPException(
            status_code=400,
            detail="Invalid action. Use time_in or time_out.",
        )

    if not photo.content_type or not photo.content_type.startswith("image/"):
        raise HTTPException(status_code=400, detail="Photo must be an image file.")

    employee = (
        db.query(Employee)
        .filter(Employee.id == employee_id, Employee.is_active == 1)
        .first()
    )

    logger.info(f"EMPLOYEE RESULT: {employee}")

    if not employee:
        raise HTTPException(
            status_code=404,
            detail="Employee not found or inactive.",
        )

    nearest_location, distance_meters, is_allowed_location = (
        find_nearest_allowed_attendance_location(
            db,
            latitude,
            longitude,
            employee_id,
        )
    )

    logger.info(
        f"LOCATION CHECK | "
        f"NEAREST={nearest_location['name'] if nearest_location else None} | "
        f"DISTANCE={round(distance_meters, 2) if distance_meters is not None else None}"
    )

    # Outside the allowed area is still accepted -- it's flagged for
    # review below instead of refused.
    outside_geofence, geofence_note, photo_label = check_attendance_geofence(
        db, latitude, longitude, employee_id
    )

    now = datetime.utcnow()
    today = datetime.now(ZoneInfo("Asia/Manila")).date()

    record = (
        db.query(AttendanceRecord)
        .filter(
            AttendanceRecord.employee_id == employee_id,
            AttendanceRecord.attendance_date == today,
        )
        .first()
    )

    logger.info(f"EXISTING ATTENDANCE: {record}")

    if action == "time_in":
        if record and record.check_in_time:
            raise HTTPException(
                status_code=400,
                detail="Employee already timed in today.",
            )
        ensure_not_per_trip(db, employee)
        ensure_no_missed_time_out(db, employee_id)

        if not record:
            record = AttendanceRecord(
                employee_id=employee_id,
                attendance_date=today,
                status="Present",
                attendance_method="KIOSK_SELFIE",
                created_by_user_id=None,
            )
            db.add(record)
            db.flush()

        record.check_in_time = now
        record.time_in_latitude = latitude
        record.time_in_longitude = longitude
        record.time_in_address = address
        record.attendance_method = "KIOSK_SELFIE"
        on_time_in(db, record)

        document_type = "ATTENDANCE_TIME_IN"
        upload_folder = f"attendance/{record.id}/time-in"

    else:
        if not record or not record.check_in_time:
            raise HTTPException(
                status_code=400,
                detail="Employee has not timed in yet.",
            )

        if record.check_out_time:
            raise HTTPException(
                status_code=400,
                detail="Employee already timed out today.",
            )

        record.check_out_time = now
        record.time_out_latitude = latitude
        record.time_out_longitude = longitude
        record.time_out_address = address
        record.attendance_method = "KIOSK_SELFIE"
        kiosk_user = db.query(User).filter(User.employee_id == employee_id).first()
        head_id, proof, missing_proof = check_work_report(
            db, record, employee_id, kiosk_user, work_accomplished, proof
        )

        document_type = "ATTENDANCE_TIME_OUT"
        upload_folder = f"attendance/{record.id}/time-out"

    file_service = FileService()
    # GPS time + location burned onto the selfie, same as driver photos.
    photo_url = file_service.upload(
        _watermark_timestamp(photo, photo_label, latitude, longitude),
        upload_folder,
    )

    # Face verification runs for both time-in and time-out now -- each
    # writes to its own time_in_/time_out_ prefixed fields (see the
    # AttendanceRecord model) so a review decision on one side never
    # overwrites the other's.
    profile_photo = (
        db.query(FileModel)
        .filter(
            FileModel.entity_type == "employee",
            FileModel.entity_id == employee_id,
            FileModel.document_type == "PROFILE_IMAGE",
        )
        .first()
    )

    face_service = FaceRecognitionService()

    face_result = face_service.compare_faces(
        profile_photo_url=profile_photo.file_url if profile_photo else None,
        attendance_photo_url=photo_url,
    )

    if action == "time_in":
        record.time_in_face_match_score = face_result["score"]
        record.time_in_face_review_status = face_result["status"]
        record.time_in_face_review_reason = face_result["reason"]
        record.time_in_face_checked_at = face_result["checked_at"]
    else:
        record.time_out_face_match_score = face_result["score"]
        record.time_out_face_review_status = face_result["status"]
        record.time_out_face_review_reason = face_result["reason"]
        record.time_out_face_checked_at = face_result["checked_at"]

    flag_side_for_geofence(record, action, outside_geofence, geofence_note)
    short_note = None
    if action == "time_out":
        short_note = apply_short_duty(db, record)
        review_time_out(db, record, head_id, missing_proof)
        save_work_proof(
            db, file_service, record, proof, photo_label, latitude, longitude, None
        )
    else:
        start_attendance_review(db, record, action)

    logger.info(f"PHOTO URL: {photo_url}")

    db.add(
        FileModel(
            entity_type="attendance",
            entity_id=record.id,
            document_type=document_type,
            file_url=photo_url,
            uploaded_by=None,
        )
    )

    db.commit()
    db.refresh(record)

    logger.info("KIOSK ATTENDANCE SUCCESS")

    done = "Time in successful." if action == "time_in" else "Time out successful."
    notes = []
    if outside_geofence:
        notes.append("You are outside the allowed attendance area, so this was flagged for review.")
    if short_note:
        notes.append(
            "This is shorter than your minimum hours of duty, so today counts as "
            "Absent until your head approves it."
        )
    return {
        "message": " ".join([done, *notes]),
        "outside_geofence": outside_geofence,
        "geofence_note": geofence_note,
        "attendance_id": record.id,
        "employee_id": record.employee_id,
        "attendance_date": str(record.attendance_date),
        "check_in_time": format_attendance_time_only(record.check_in_time),
        "check_out_time": format_attendance_time_only(record.check_out_time),
        "photo_url": photo_url,
        "next_action": "time_out" if action == "time_in" else "completed",
        "distance_meters": round(distance_meters, 2) if distance_meters is not None else None,
        "allowed_radius_meters": nearest_location["radius_meters"] if nearest_location else None,
        "nearest_allowed_location": nearest_location["name"] if nearest_location else None,
        "short_duty": bool(short_note),
        "face_match_score": face_result["score"],
        "face_review_status": face_result["status"],
        "face_review_reason": face_result["reason"],
    }


# =========================
# BELL: time in/out outside the geofence, still waiting for review
#
# For the people who can approve/reject them: superadmin, or the
# Attendance grid view granted with "Can edit: Yes". Last 7 days; a
# side drops off once it's approved or rejected.
# =========================
GEOFENCE_PENDING_STATUSES = REVIEW_PENDING_STATUSES


@router.get("/geofence-alerts")
def get_geofence_alerts(
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    # Superadmin / Attendance grid "Can edit" grant: every one. An org
    # chart head: only the ones whose turn is with them.
    sees_all = has_editable_grant(db, current_user, ["hris.attendance_grid_view"])
    team = team_scope(db, current_user)
    since = datetime.now(ZoneInfo("Asia/Manila")).date() - timedelta(days=6)
    records = (
        db.query(AttendanceRecord)
        .options(joinedload(AttendanceRecord.employee))
        .filter(
            AttendanceRecord.attendance_date >= since,
            or_(
                and_(
                    AttendanceRecord.time_in_outside_geofence.is_(True),
                    AttendanceRecord.time_in_face_review_status.in_(
                        GEOFENCE_PENDING_STATUSES
                    ),
                ),
                and_(
                    or_(
                        AttendanceRecord.time_out_outside_geofence.is_(True),
                        AttendanceRecord.work_proof_missing.is_(True),
                    ),
                    AttendanceRecord.time_out_face_review_status.in_(
                        GEOFENCE_PENDING_STATUSES
                    ),
                ),
            ),
        )
        .all()
    )

    alerts = []
    for record in records:
        employee = record.employee
        name = (
            f"{employee.first_name} {employee.last_name}"
            if employee
            else f"Employee #{record.employee_id}"
        )
        for side, label, when in (
            ("time_in", "Time In", record.check_in_time),
            ("time_out", "Time Out", record.check_out_time),
        ):
            no_proof = side == "time_out" and bool(record.work_proof_missing)
            if (
                (getattr(record, f"{side}_outside_geofence") or no_proof)
                and getattr(record, f"{side}_face_review_status")
                in GEOFENCE_PENDING_STATUSES
                and (sees_all or _current_approver(db, record, side) == current_user.id)
                and (team is None or record.employee_id in team["employee_ids"])
            ):
                alerts.append(
                    {
                        "key": f"{record.id}-{side}",
                        "attendance_id": record.id,
                        "employee_name": name,
                        "side": side,
                        "side_label": label,
                        "attendance_date": str(record.attendance_date),
                        "time": format_attendance_time_only(when),
                        "note": " ".join(
                            n
                            for n in (
                                getattr(record, f"{side}_geofence_note"),
                                NO_PROOF_NOTE if no_proof else None,
                            )
                            if n
                        ),
                        "_sort": when or datetime.min,
                    }
                )
    alerts.sort(key=lambda a: a["_sort"], reverse=True)
    for a in alerts:
        a.pop("_sort")
    return alerts


def _current_approver(db: Session, record, side: str) -> int | None:
    """Whose turn it really is today -- an approver who's absent / on
    leave today is skipped to the next head up."""
    chain = [int(i) for i in load_json_list(getattr(record, f"{side}_review_chain"))]
    if not chain:
        return None
    index, _ = effective_step(db, chain, getattr(record, f"{side}_review_step") or 0)
    return chain[index] if index < len(chain) else None


def _get_review_record(db: Session, attendance_id: int, side: str, current_user: User):
    """The record, plus whether the caller is the org chart head whose
    turn it is (vs. a superadmin / Attendance grid "Can edit" grant,
    who can approve or reject at any point)."""
    attendance = (
        db.query(AttendanceRecord).filter(AttendanceRecord.id == attendance_id).first()
    )
    if not attendance:
        raise HTTPException(status_code=404, detail="Attendance record not found.")
    ensure_in_team(db, current_user, attendance.employee_id)
    is_turn = (
        getattr(attendance, f"{side}_face_review_status") in REVIEW_PENDING_STATUSES
        and _current_approver(db, attendance, side) == current_user.id
    )
    if not is_turn and not has_editable_grant(
        db, current_user, ["hris.attendance_grid_view"]
    ):
        raise HTTPException(
            status_code=403, detail="You can't review this attendance."
        )
    return attendance, is_turn


@router.post("/{attendance_id}/approve")
def approve_attendance(
    attendance_id: int,
    side: str = Query("time_in", pattern="^(time_in|time_out)$"),
    # Required when passing it up to the next head (what they checked).
    remarks: str | None = Body(None, embed=True),
    # Missed time out: the approver may correct the time ("HH:MM").
    time_out: str | None = Body(None, embed=True),
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    attendance, is_turn = _get_review_record(db, attendance_id, side, current_user)
    missed = side == "time_out" and attendance.time_out_face_review_status == "MISSED_TIME_OUT"
    if missed and time_out:
        attendance.missed_out_requested_at = _missed_time_utc(attendance, time_out)
    ensure_unlocked(db, attendance.employee_id, attendance.attendance_date, "attendance")

    if getattr(attendance, f"{side}_face_review_status") not in REVIEW_PENDING_STATUSES:
        raise HTTPException(status_code=400, detail="This attendance isn't waiting for review.")

    # Org chart chain: the head whose turn it is (approvers out today are
    # skipped) passes it up to the next head; the last one (or a
    # superadmin) finishes it.
    chain = [int(i) for i in load_json_list(getattr(attendance, f"{side}_review_chain"))]
    step = getattr(attendance, f"{side}_review_step") or 0
    acting, skipped = acting_index(db, chain, step, current_user.id) if chain else (None, [])
    passes_up = is_turn and acting is not None and acting < len(chain) - 1

    # A head (not superadmin) approving their own team's attendance from
    # the review grid, when it isn't their chain turn: it still goes up to
    # the heads above them (Attendance ticked) for the final approval,
    # instead of being final -- unless there's no one above.
    is_superadmin = (getattr(current_user.role, "value", current_user.role) or "") == "superadmin"
    if not is_turn and not is_superadmin and _team_scope(db, current_user) is not None:
        already = any(
            entry.get("user_id") == current_user.id and entry.get("action") == "approved"
            for entry in load_json_list(getattr(attendance, f"{side}_review_log"))
        )
        if already:
            raise HTTPException(
                status_code=400,
                detail="You already approved this -- it's waiting for the next head.",
            )
        approver_employee = (
            db.query(Employee).filter(Employee.id == current_user.employee_id).first()
            if current_user.employee_id
            else None
        )
        upper = resolve_chain(db, approver_employee, current_user, "attendance")
        scope = _team_scope(db, current_user) or {}
        if attendance.employee_id in scope.get("covered_ids", set()):
            # Also covers: the covering head takes the person's own head's
            # step; the rest of that person's chain stays the same.
            person = db.get(Employee, attendance.employee_id)
            owner = db.query(User).filter(User.employee_id == attendance.employee_id).first()
            own_chain = chain or resolve_chain(db, person, owner, "attendance")
            upper = [uid for uid in own_chain[1:] if uid != current_user.id]
        if upper:
            # Record their approval as the first step, then the heads above.
            chain = [current_user.id] + [uid for uid in upper if uid != current_user.id]
            step, skipped, acting = 0, [], 0
            passes_up = True
    if passes_up and not (remarks or "").strip():
        raise HTTPException(
            status_code=400,
            detail="Add remarks for the next approver (what you checked).",
        )
    log = log_skipped(db, getattr(attendance, f"{side}_review_log"), chain, skipped)
    setattr(
        attendance,
        f"{side}_review_log",
        append_log(log, current_user, "approved", (remarks or "").strip() or None),
    )

    message = "Attendance approved."
    if passes_up:
        setattr(attendance, f"{side}_review_chain", dump_chain(chain))
        setattr(attendance, f"{side}_review_step", acting + 1)
        # Keep it waiting for review (a face-check status stays as is).
        if getattr(attendance, f"{side}_face_review_status") not in REVIEW_PENDING_STATUSES:
            setattr(attendance, f"{side}_face_review_status", "NEEDS_REVIEW")
        next_user = db.get(User, chain[acting + 1])
        message = (
            f"Approved -- passed to {display_name(next_user) if next_user else 'the next head'}"
            " for the final approval."
        )
    else:
        if acting is not None:
            setattr(attendance, f"{side}_review_step", acting)
        setattr(attendance, f"{side}_face_review_status", "APPROVED")
        if side == "time_out" and attendance.short_duty and attendance.status == "Absent":
            log_adjustment(
                db, attendance, "status", "Absent", "Present", current_user,
                "Short duty approved",
            )
            attendance.status = "Present"
            message = "Approved -- the day counts as Present."
        if missed and attendance.missed_out_requested_at:
            log_adjustment(
                db,
                attendance,
                "check_out_time",
                None,
                _ph_stamp(attendance.missed_out_requested_at),
                current_user,
                f"Missed time out approved: {attendance.missed_out_reason or ''}".strip(),
            )
            attendance.check_out_time = attendance.missed_out_requested_at
            message = "Time out approved and saved."

    db.commit()
    db.refresh(attendance)

    return {
        "message": message,
        "attendance_id": attendance.id,
        "side": side,
        "status": getattr(attendance, f"{side}_face_review_status"),
    }


@router.post("/{attendance_id}/reject")
def reject_attendance(
    attendance_id: int,
    side: str = Query("time_in", pattern="^(time_in|time_out)$"),
    remarks: str | None = Body(None, embed=True),
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    attendance, _ = _get_review_record(db, attendance_id, side, current_user)
    ensure_unlocked(db, attendance.employee_id, attendance.attendance_date, "attendance")

    setattr(
        attendance,
        f"{side}_review_log",
        append_log(
            getattr(attendance, f"{side}_review_log"),
            current_user,
            "rejected",
            (remarks or "").strip() or None,
        ),
    )
    setattr(attendance, f"{side}_face_review_status", "REJECTED")

    db.commit()
    db.refresh(attendance)

    return {
        "message": "Attendance rejected.",
        "attendance_id": attendance.id,
        "side": side,
        "status": getattr(attendance, f"{side}_face_review_status"),
    }


@router.post("/{attendance_id}/rotate-photo")
def rotate_attendance_photo(
    attendance_id: int,
    side: str = Query("time_in", pattern="^(time_in|time_out)$"),
    degrees: int = Body(90, embed=True),
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Turn a sideways selfie upright (same people who can review it).
    Saved as a new file -- the original is kept -- then the face match
    is re-run so the score reflects the upright photo."""
    attendance, _ = _get_review_record(db, attendance_id, side, current_user)
    photo = (
        db.query(FileModel)
        .filter(
            FileModel.entity_type == "attendance",
            FileModel.entity_id == attendance.id,
            FileModel.document_type == PHOTO_SIDES[side],
        )
        .order_by(FileModel.id.desc())
        .first()
    )
    if not photo:
        raise HTTPException(status_code=404, detail="This side has no photo.")
    try:
        photo.file_url = rotate_stored_photo(photo.file_url, degrees)
    except (ValueError, FileNotFoundError) as error:
        raise HTTPException(status_code=400, detail=str(error))
    rescore_side(db, attendance, side, photo.file_url)
    db.commit()
    return {
        "photo_url": photo.file_url,
        "review_status": getattr(attendance, f"{side}_face_review_status"),
        "review_reason": getattr(attendance, f"{side}_face_review_reason"),
        "face_match_score": getattr(attendance, f"{side}_face_match_score"),
    }


def _can_set_missed(db: Session, user: User, record) -> bool:
    """Superadmin / Attendance grid "Can edit", or one of the employee's
    Org Chart attendance approvers."""
    if has_editable_grant(db, user, ["hris.attendance_grid_view"]):
        return True
    employee = record.employee or db.get(Employee, record.employee_id)
    owner = db.query(User).filter(User.employee_id == record.employee_id).first()
    return user.id in resolve_chain(db, employee, owner, "attendance")


@router.post("/{attendance_id}/set-missed-time-out")
def set_missed_time_out(
    attendance_id: int,
    time_out: str = Body(..., embed=True),
    remarks: str | None = Body(None, embed=True),
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """A head enters the time out for a day their person forgot (before
    the person files it) -- saved right away."""
    record = db.query(AttendanceRecord).filter(AttendanceRecord.id == attendance_id).first()
    if not record:
        raise HTTPException(status_code=404, detail="Attendance record not found.")
    ensure_not_self(current_user, record.employee_id)
    if not _can_set_missed(db, current_user, record):
        raise HTTPException(status_code=403, detail="You can't set this time out.")
    if record.check_out_time is not None:
        raise HTTPException(status_code=400, detail="That day already has a time out.")
    ensure_unlocked(db, record.employee_id, record.attendance_date, "attendance")
    out = _missed_time_utc(record, time_out)
    note = (remarks or "").strip() or None
    log_adjustment(
        db, record, "check_out_time", None, _ph_stamp(out), current_user,
        f"Missed time out set by head{': ' + note if note else ''}",
    )
    record.check_out_time = out
    record.missed_out_requested_at = out
    record.missed_out_filed_at = record.missed_out_filed_at or datetime.utcnow()
    record.time_out_face_review_status = "APPROVED"
    record.time_out_face_review_reason = "Forgot to time out -- set by head."
    record.time_out_review_log = append_log(
        record.time_out_review_log, current_user, "approved", note or "Set the missed time out"
    )
    db.commit()
    return {"message": "Time out saved.", "attendance_id": record.id}


class MissedTimeOutIn(BaseModel):
    attendance_id: int
    time_out: str  # "HH:MM", PH
    reason: str


@router.get("/missed-time-out")
def get_my_missed_time_out(
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """The earlier day I still have to enter a time out for (or null)."""
    return {"missed_time_out": missed_payload(find_missed_time_out(db, current_user.employee_id))}


@router.post("/missed-time-out")
def file_my_missed_time_out(
    payload: MissedTimeOutIn,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    record = db.query(AttendanceRecord).filter(AttendanceRecord.id == payload.attendance_id).first()
    if not record or record.employee_id != current_user.employee_id:
        raise HTTPException(status_code=404, detail="Attendance record not found.")
    file_missed_time_out(db, record, payload.time_out, payload.reason, current_user)
    db.commit()
    return {
        "message": "Sent to your head for approval.",
        "missed_time_out": missed_payload(find_missed_time_out(db, current_user.employee_id)),
    }


class KioskMissedTimeOutIn(MissedTimeOutIn):
    employee_id: int


@router.post("/kiosk/missed-time-out")
def kiosk_file_missed_time_out(
    payload: KioskMissedTimeOutIn,
    db: Session = Depends(get_db),
):
    """Kiosk version (same as kiosk time in -- by employee ID)."""
    record = db.query(AttendanceRecord).filter(AttendanceRecord.id == payload.attendance_id).first()
    if not record or record.employee_id != payload.employee_id:
        raise HTTPException(status_code=404, detail="Attendance record not found.")
    owner = db.query(User).filter(User.employee_id == payload.employee_id).first()
    file_missed_time_out(db, record, payload.time_out, payload.reason, owner)
    db.commit()
    return {
        "message": "Sent to the head for approval.",
        "missed_time_out": missed_payload(find_missed_time_out(db, payload.employee_id)),
    }


# Kiosk: the time they left plus a reference file (a photo or PDF -- e.g.
# a screenshot of a message, a gate log) instead of typing a reason.
REFERENCE_MAX_BYTES = 15 * 1024 * 1024
REFERENCE_TYPES = ("image/", "application/pdf")


@router.post("/kiosk/missed-time-out/reference")
def kiosk_file_missed_time_out_with_reference(
    employee_id: int = Form(...),
    attendance_id: int = Form(...),
    time_out: str = Form(...),
    reference: UploadFile = File(...),
    reason: str | None = Form(None),
    db: Session = Depends(get_db),
):
    record = db.query(AttendanceRecord).filter(AttendanceRecord.id == attendance_id).first()
    if not record or record.employee_id != employee_id:
        raise HTTPException(status_code=404, detail="Attendance record not found.")
    content_type = (reference.content_type or "").lower()
    if not content_type.startswith(REFERENCE_TYPES):
        raise HTTPException(status_code=400, detail="The reference has to be a photo or a PDF.")
    reference.file.seek(0, 2)
    size = reference.file.tell()
    reference.file.seek(0)
    if size > REFERENCE_MAX_BYTES:
        raise HTTPException(status_code=400, detail="The reference file is too big (15 MB max).")
    if size == 0:
        raise HTTPException(status_code=400, detail="The reference file is empty.")
    owner = db.query(User).filter(User.employee_id == employee_id).first()
    file_missed_time_out(db, record, time_out, reason, owner, has_reference=True)
    db.add(
        FileModel(
            entity_type="attendance",
            entity_id=record.id,
            document_type=MISSED_OUT_REFERENCE,
            file_url=FileService().upload(reference, f"attendance/{record.id}/missed-time-out"),
            uploaded_by=owner.id if owner else None,
        )
    )
    db.commit()
    return {
        "message": "Sent to the head for approval.",
        "missed_time_out": missed_payload(find_missed_time_out(db, employee_id)),
    }


def _my_part(db: Session, record, side: str, user: User) -> dict:
    """For the Approvals list: whose turn it is, and whether I already
    approved it (then it just waits for the next head -- no buttons,
    except for a superadmin who can still finish it)."""
    current = _current_approver(db, record, side)
    approved = any(
        entry.get("user_id") == user.id and entry.get("action") == "approved"
        for entry in load_json_list(getattr(record, f"{side}_review_log"))
    )
    is_superadmin = (getattr(user.role, "value", user.role) or "") == "superadmin"
    waiting_user = db.get(User, current) if current and current != user.id else None
    return {
        "my_turn": current == user.id,
        "you_approved": approved,
        "waiting_on": display_name(waiting_user) if waiting_user else None,
        "can_act": is_superadmin or not (approved and current != user.id),
    }


# =========================
# ATTENDANCE WAITING ON ME (org chart heads)
# =========================
@router.get("/for-my-approval")
def get_attendance_for_my_approval(
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Time in/out sides waiting for review (last 30 days), newest first:
    the ones whose turn is with me on the org chart chain -- or, for a
    superadmin / Attendance grid "Can edit" grant, every pending one
    (an org chart head still only their team)."""
    since = datetime.now(ZoneInfo("Asia/Manila")).date() - timedelta(days=30)
    sees_all = has_editable_grant(db, current_user, ["hris.attendance_grid_view"])
    team = team_scope(db, current_user)
    records = (
        db.query(AttendanceRecord)
        .options(joinedload(AttendanceRecord.employee))
        .filter(
            AttendanceRecord.attendance_date >= since,
            or_(
                AttendanceRecord.time_in_face_review_status.in_(REVIEW_PENDING_STATUSES),
                AttendanceRecord.time_out_face_review_status.in_(REVIEW_PENDING_STATUSES),
            )
            if sees_all
            else or_(
                AttendanceRecord.time_in_review_chain.isnot(None),
                AttendanceRecord.time_out_review_chain.isnot(None),
            ),
        )
        .all()
    )
    if team is not None:
        records = [r for r in records if r.employee_id in team["employee_ids"]]
    photos = {
        (f.entity_id, f.document_type): f.file_url
        for f in db.query(FileModel).filter(
            FileModel.entity_type == "attendance",
            FileModel.entity_id.in_([r.id for r in records] or [0]),
        )
    }
    items = []
    for record in records:
        employee = record.employee
        for side, label, when in (
            ("time_in", "Time In", record.check_in_time),
            ("time_out", "Time Out", record.check_out_time),
        ):
            if (
                side == "time_out"
                and not record.check_out_time
                and record.time_out_face_review_status != "MISSED_TIME_OUT"
            ):
                continue
            if (
                getattr(record, f"{side}_face_review_status") in REVIEW_PENDING_STATUSES
                and (sees_all or _current_approver(db, record, side) == current_user.id)
            ):
                items.append(
                    {
                        "key": f"{record.id}-{side}",
                        "attendance_id": record.id,
                        "side": side,
                        "side_label": label,
                        "employee_name": (
                            f"{employee.first_name} {employee.last_name}"
                            if employee
                            else f"Employee #{record.employee_id}"
                        ),
                        "position": employee.position if employee else None,
                        "attendance_date": str(record.attendance_date),
                        "time": format_attendance_time_only(when),
                        "address": getattr(record, f"{side}_address"),
                        "photo_url": photos.get(
                            (record.id, f"ATTENDANCE_{side.upper()}")
                        ),
                        "outside_geofence": bool(
                            getattr(record, f"{side}_outside_geofence")
                        ),
                        "review_status": getattr(record, f"{side}_face_review_status"),
                        "review_reason": getattr(record, f"{side}_face_review_reason"),
                        **_my_part(db, record, side, current_user),
                        **(
                            {
                                "missed_time_out": {
                                    "time_in": format_attendance_time_only(record.check_in_time),
                                    "requested_time": format_attendance_time_only(
                                        record.missed_out_requested_at
                                    ),
                                    "requested_hhmm": utc_to_ph(
                                        record.missed_out_requested_at
                                    ).strftime("%H:%M")
                                    if record.missed_out_requested_at
                                    else None,
                                    "reason": record.missed_out_reason,
                                    "reference_url": photos.get((record.id, MISSED_OUT_REFERENCE)),
                                    "filed": True,
                                }
                            }
                            if side == "time_out"
                            and record.time_out_face_review_status == "MISSED_TIME_OUT"
                            else {}
                        ),
                        **(
                            {
                                "work_accomplished": record.work_accomplished,
                                "work_proof_missing": bool(record.work_proof_missing),
                                "work_proof_url": photos.get((record.id, "WORK_PROOF")),
                            }
                            if side == "time_out"
                            else {}
                        ),
                        **describe_chain(
                            db,
                            getattr(record, f"{side}_review_chain"),
                            getattr(record, f"{side}_review_step"),
                            getattr(record, f"{side}_review_log"),
                            False,
                        ),
                        "_sort": when or datetime.min,
                    }
                )
    # Forgot to time out and hasn't filed it yet: the head can enter the
    # time out themselves.
    unfiled = open_missed_records(db)
    if team is not None:
        unfiled = [r for r in unfiled if r.employee_id in team["employee_ids"]]
    unfiled_photos = {
        f.entity_id: f.file_url
        for f in db.query(FileModel).filter(
            FileModel.entity_type == "attendance",
            FileModel.document_type == "ATTENDANCE_TIME_IN",
            FileModel.entity_id.in_([r.id for r in unfiled] or [0]),
        )
    }
    for record in unfiled:
        if not (sees_all or _can_set_missed(db, current_user, record)):
            continue
        employee = record.employee
        items.append(
            {
                "key": f"{record.id}-missed",
                "attendance_id": record.id,
                "side": "time_out",
                "side_label": "No Time Out",
                "employee_name": (
                    f"{employee.first_name} {employee.last_name}"
                    if employee
                    else f"Employee #{record.employee_id}"
                ),
                "position": employee.position if employee else None,
                "attendance_date": str(record.attendance_date),
                "time": None,
                "address": record.time_in_address,
                "photo_url": unfiled_photos.get(record.id),
                "outside_geofence": False,
                "review_status": "MISSED_TIME_OUT_UNFILED",
                "review_reason": "Forgot to time out -- not filed yet. You can enter it.",
                "missed_time_out": {
                    "time_in": format_attendance_time_only(record.check_in_time),
                    "requested_time": None,
                    "requested_hhmm": None,
                    "reason": None,
                    "filed": False,
                },
                "approval_steps": [],
                "approval_log": [],
                "_sort": record.check_in_time or datetime.min,
            }
        )

    items.sort(key=lambda i: i["_sort"], reverse=True)
    for i in items:
        i.pop("_sort")
    return items


@router.patch("/{attendance_id}/adjust-time")
def adjust_attendance_time(
    attendance_id: int,
    payload: AttendanceTimeAdjust,
    db: Session = Depends(get_db),
    current_user: User = Depends(
        require_superadmin_or_editable(["hris.attendance_list_view", "hris.attendance_grid_view"])
    ),
):
    # Editing/overriding an already-recorded attendance time: superadmin,
    # or an Attendance view granted with "Can edit: Yes" (see
    # AttendanceGridReview.jsx / AttendanceTable.jsx on the frontend,
    # which hide these controls from everyone else).
    attendance = (
        db.query(AttendanceRecord).filter(AttendanceRecord.id == attendance_id).first()
    )

    if not attendance:
        raise HTTPException(
            status_code=404,
            detail="Attendance record not found.",
        )
    # Times now change through Time Corrections (filed by the employee and
    # approved up the chain). Direct edits are left to superadmin only.
    if not _is_superadmin_user(current_user):
        raise HTTPException(
            status_code=403,
            detail="Times can't be edited directly. File a Time Correction instead.",
        )
    ensure_in_team(db, current_user, attendance.employee_id)
    ensure_unlocked(db, attendance.employee_id, attendance.attendance_date, "attendance")

    try:
        new_times = {
            field: PH_TZ.localize(
                datetime.strptime(value, "%Y-%m-%d %H:%M:%S")
            ).astimezone(UTC)
            for field, value in (
                ("check_in_time", payload.check_in_time),
                ("check_out_time", payload.check_out_time),
            )
            if value
        }
    except ValueError:
        raise HTTPException(
            status_code=400,
            detail=("Invalid datetime format. " "Use YYYY-MM-DD HH:MM:SS"),
        )

    # Every change is logged (old -> new, who, when, why). Overwriting a
    # time that was already there needs a reason.
    for field, new_value in new_times.items():
        old_stamp = _ph_stamp(getattr(attendance, field))
        new_stamp = _ph_stamp(new_value)
        if old_stamp == new_stamp:
            continue
        # A hand-entered record is auto-stamped with the time it was
        # entered; setting its real time the first time isn't a change.
        if (
            attendance.attendance_method == "MANUAL"
            and not db.query(AttendanceAdjustment.id)
            .filter(
                AttendanceAdjustment.attendance_id == attendance.id,
                AttendanceAdjustment.field == field,
            )
            .first()
        ):
            old_stamp = None
        if old_stamp and not (payload.reason or "").strip():
            raise HTTPException(
                status_code=400,
                detail="Give a reason for changing the recorded time.",
            )
        log_adjustment(
            db, attendance, field, old_stamp, new_stamp, current_user, payload.reason
        )
        setattr(attendance, field, new_value)

    db.commit()
    db.refresh(attendance)

    return {
        "message": "Attendance adjusted successfully.",
        "attendance_id": attendance.id,
        "check_in_time": attendance.check_in_time,
        "check_out_time": attendance.check_out_time,
    }
