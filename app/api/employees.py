import json
from fastapi import APIRouter, Depends, Form, HTTPException, UploadFile, File
from datetime import datetime, timedelta
from typing import List
from fastapi.params import Query
from sqlalchemy import case
from sqlalchemy.orm import Session, joinedload
from app.api import users
from app.core.database import get_db
from app.core.cache import cached

from app.utils.response import api_response

from app.models.employee_emergency import EmployeeEmergencyContact
from app.models.employee_family import EmployeeFamilyDetails
from app.models.employee_government import EmployeeGovernmentDetails
from app.models.employee_personal import EmployeePersonalDetails
from app.models.employee_education import EmployeeEducation
from app.models.employee_employment import EmployeeEmploymentHistory
from app.models.employee_reference import EmployeeReference
from app.models.employee_bank import EmployeeBank
from app.models.employees import Employee
from app.models.user import User
from app.models.schedule_template import ScheduleTemplate
from app.core.dependencies import get_current_user, require_role_or_module
from app.services import confidential
from app.services.cv_parser import parse_cv
from app.models.files import File as FileModel
from app.services.file_service import FileService
from app.models.employee_inactive import EmployeeInactiveRecord
from app.services.user_service import sync_users_with_employee
from app.services.employee_documents import expiry_map, expiry_payload, save_expiries

# tpc_files rows logging every Employment Files upload (history).
FILE_HISTORY_ENTITY = "employee_file_history"

router = APIRouter(prefix="/employees", tags=["Employees"])

# Changing employee records: admin role by default, or anyone granted
# HRIS -> Employees (Module Assignment / Org Chart); "Can edit: No"
# makes it view-only. Reading stays open -- many pages use the list.
_require_employee_editor = require_role_or_module(
    roles=["admin"], module_key="hris.employees"
)


# Salary and allowance: only a superadmin enters them (any value from
# someone else is ignored). Seeing them on the employee screens: only a
# superadmin, or the employee on their own record. The Payroll page asks
# for the list with for_payroll=1 and then Payroll access is enough too
# (it needs the rates to compute pay). Everyone else gets them left out
# of every response.
PAY_FIELDS = ("daily_rate", "monthly_basic", "monthly_allow")


def _sees_pay(user: User | None) -> bool:
    return bool(user) and (getattr(user.role, "value", user.role) or "") == "superadmin"


def _reads_pay(db: Session, user: User | None, for_payroll: bool = False) -> bool:
    """Seeing the figures: superadmin; for the Payroll page (for_payroll),
    Payroll access as well."""
    if _sees_pay(user):
        return True
    if not for_payroll:
        return False
    from app.services.approval_chain import can_view_all_payroll

    return can_view_all_payroll(db, user)


def _strip_pay(data: dict) -> dict:
    return {k: v for k, v in data.items() if k not in PAY_FIELDS}


def _without_pay(data: dict, user: User | None, db: Session | None = None) -> dict:
    if _sees_pay(user) or (db is not None and _reads_pay(db, user)):
        return data
    return _strip_pay(data)


def _has_employees_access(db: Session, user: User | None) -> bool:
    try:
        _require_employee_editor(None, user, db)
        return True
    except HTTPException:
        return False


def validate_employee_required_fields(data):
    errors = {}

    required_fields = {
        "first_name": "First Name",
        "last_name": "Last Name",
        "department": "Department",
        "position": "Position",
        "date_hired": "Date Hired",
        "employment_type": "Employment Type",
        "payroll_type": "Payroll Type",
    }

    for field, label in required_fields.items():
        value = data.get(field)

        if value is None or str(value).strip() == "":
            errors[field] = f"{label} is required"

    return errors


def validate_schedule_template(
    db,
    schedule_template_id,
):
    schedule = (
        db.query(ScheduleTemplate)
        .filter(ScheduleTemplate.id == schedule_template_id)
        .first()
    )

    if not schedule:
        raise HTTPException(
            status_code=404,
            detail="Schedule template not found",
        )

    return schedule


def parse_date(value: str):
    if not value:
        return None
    return datetime.strptime(value, "%Y-%m-%d").date()


def safe_json_loads(value: str, field_name: str):
    try:
        return json.loads(value or "[]")
    except ValueError:
        raise HTTPException(
            status_code=400, detail=f"Invalid JSON format for {field_name}"
        )


# ==============================
# Employee List (Only Active)
# ==============================
def _employee_list_rows(db: Session, is_active: int) -> list[dict]:
    department_order = case(
        (Employee.department == "Admin", 1),
        (Employee.department == "Yard", 2),
        (Employee.department == "Motorpool", 3),
        (Employee.department == "Dumptruck", 4),
        (Employee.department == "Labor", 5),
        (Employee.department == "CdcDriver", 6),
        (Employee.department == "CdcHelper", 7),
        (Employee.department == "CpdcDriver", 8),
        (Employee.department == "CpdcHelper", 9),
        else_=100,
    )

    # `joinedload` eager-loads schedule_template in the same query - without
    # it, accessing `emp.schedule_template` below for every employee in the
    # list triggers one extra SELECT per employee (classic N+1), which is
    # the main reason this endpoint was slow with a large roster.
    employees = (
        db.query(Employee)
        .options(joinedload(Employee.schedule_template))
        .filter(Employee.is_active == is_active)
        .order_by(
            department_order,
            Employee.last_name.asc(),
        )
        .all()
    )

    employee_ids = [emp.id for emp in employees]

    # Only look up users linked to the employees actually being returned,
    # and only the two columns needed - not every column of every user
    # in the system.
    user_lookup = dict(
        db.query(User.employee_id, User.id)
        .filter(User.employee_id.in_(employee_ids))
        .all()
        if employee_ids
        else []
    )

    files = (
        db.query(FileModel)
        .filter(
            FileModel.entity_type == "employee",
            FileModel.entity_id.in_(employee_ids),
        )
        .all()
        if employee_ids
        else []
    )

    # Which government contributions payroll deducts (HRIS -> Government
    # Contributions).
    gov_flags = {
        g.employee_id: {
            "sss": bool(g.has_sss),
            "philhealth": bool(g.has_philhealth),
            "pagibig": bool(g.has_pagibig),
            "tax": bool(g.has_tax),
        }
        for g in (
            db.query(EmployeeGovernmentDetails)
            .filter(EmployeeGovernmentDetails.employee_id.in_(employee_ids))
            .all()
            if employee_ids
            else []
        )
    }

    # Bank type only (BDO, GoTyme...): the account name/number stay out
    # of the list. Shown to those who see pay (Payroll export).
    bank_types = dict(
        db.query(EmployeeBank.employee_id, EmployeeBank.bank_type)
        .filter(EmployeeBank.employee_id.in_(employee_ids))
        .all()
        if employee_ids
        else []
    )

    files_map = {}
    for file in files:
        files_map.setdefault(file.entity_id, []).append(
            {
                "document_type": file.document_type,
                "file_url": file.file_url,
            }
        )

    response = [
        {
            "id": emp.id,
            "user_id": user_lookup.get(emp.id),
            "first_name": emp.first_name,
            "middle_name": emp.middle_name,
            "last_name": emp.last_name,
            "suffix": emp.suffix,
            "email": emp.email,
            "position": emp.position,
            "date_hired": str(emp.date_hired) if emp.date_hired else None,
            "department": emp.department,
            "daily_rate": float(emp.daily_rate) if emp.daily_rate is not None else None,
            "monthly_basic": (
                float(emp.monthly_basic) if emp.monthly_basic is not None else None
            ),
            "monthly_allow": (
                float(emp.monthly_allow) if emp.monthly_allow is not None else None
            ),
            "employment_type": emp.employment_type,
            "payroll_type": emp.payroll_type,
            "bank_type": bank_types.get(emp.id),
            "contributions": gov_flags.get(
                emp.id, {"sss": False, "philhealth": False, "pagibig": False, "tax": False}
            ),
            "schedule_template_id": emp.schedule_template_id,
            "allow_schedule_change": bool(emp.allow_schedule_change),
            "also_helper": bool(emp.also_helper),
            "schedule_template": (
                {
                    "id": emp.schedule_template.id,
                    "name": emp.schedule_template.name,
                    "monday_in": emp.schedule_template.monday_in,
                    "monday_out": emp.schedule_template.monday_out,
                    "tuesday_in": emp.schedule_template.tuesday_in,
                    "tuesday_out": emp.schedule_template.tuesday_out,
                    "wednesday_in": emp.schedule_template.wednesday_in,
                    "wednesday_out": emp.schedule_template.wednesday_out,
                    "thursday_in": emp.schedule_template.thursday_in,
                    "thursday_out": emp.schedule_template.thursday_out,
                    "friday_in": emp.schedule_template.friday_in,
                    "friday_out": emp.schedule_template.friday_out,
                    "saturday_in": emp.schedule_template.saturday_in,
                    "saturday_out": emp.schedule_template.saturday_out,
                    "sunday_in": emp.schedule_template.sunday_in,
                    "sunday_out": emp.schedule_template.sunday_out,
                    "is_trip_based": bool(emp.schedule_template.is_trip_based),
                    "work_days": emp.schedule_template.work_days,
                }
                if emp.schedule_template
                else None
            ),
            "is_active": emp.is_active,
            "is_available": emp.is_available,
            "created_by_user_id": emp.created_by_user_id,
            "files": files_map.get(emp.id, []),
        }
        for emp in employees
    ]
    return response


@router.get("/")
def get_employees(
    is_active: int = Query(
        1, description="Filter by active status: 1 for active, 0 for inactive"
    ),
    for_payroll: bool = Query(False, description="Payroll page: Payroll access also sees rates"),
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    # Same for everyone (shared cache, cleared on any change to employees,
    # users, their files, government details or schedules); pay is hidden
    # per user afterwards.
    rows = cached("employees", ("list", is_active), lambda: _employee_list_rows(db, is_active))
    sees_pay = _reads_pay(db, current_user, for_payroll)
    # Many pages use this list (pickers, names, photos); the employees'
    # documents only go to people with Employees access.
    sees_documents = _has_employees_access(db, current_user)
    response = []
    for row in rows:
        if not sees_pay:
            row = {k: v for k, v in _strip_pay(row).items() if k != "bank_type"}
        if not sees_documents:
            row = {
                **row,
                "files": [
                    f for f in row.get("files") or []
                    if (f.get("document_type") or "").upper() == "PROFILE_IMAGE"
                ],
            }
        response.append(row)

    return api_response(response)


# ==============================
# Employee Detail
# ==============================
@router.get("/me")
def get_my_employee_profile(
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """My Profile: the logged-in person's own employee record (read-only).
    Open to everyone with a login linked to an employee."""
    if not current_user.employee_id:
        raise HTTPException(
            status_code=404,
            detail="Your account isn't linked to an employee record.",
        )
    return get_employee_detail(current_user.employee_id, db, current_user)


@router.get("/me/salary")
def get_my_salary(
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """My Profile -> Salary: your own current pay and how it changed
    (from Work History). Only ever your own record."""
    if not current_user.employee_id:
        raise HTTPException(
            status_code=404,
            detail="Your account isn't linked to an employee record.",
        )
    employee = _employee_or_404(db, current_user.employee_id)

    def money(value):
        return float(value) if value is not None else None

    def pay(source) -> dict:
        return {
            "payroll_type": source.payroll_type,
            "daily_rate": money(source.daily_rate),
            "monthly_basic": money(source.monthly_basic),
            "monthly_allow": money(source.monthly_allow),
        }

    rows = (
        db.query(EmployeeJobChange)
        .filter(
            EmployeeJobChange.employee_id == employee.id,
            EmployeeJobChange.status.in_(("APPLIED", "SCHEDULED")),
        )
        .order_by(EmployeeJobChange.effective_date.asc(), EmployeeJobChange.id.asc())
        .all()
    )
    history, previous = [], None
    for row in rows:
        current = pay(row)
        if previous is None or current != previous:
            history.append(
                {
                    "effective_date": row.effective_date.isoformat(),
                    "status": row.status,  # APPLIED / SCHEDULED (future)
                    "kind": row.kind,
                    "position": row.position,
                    "department": row.department,
                    **current,
                    "previous": previous,
                    "reason": row.reason,
                }
            )
            previous = current
    history.reverse()  # newest first

    return {
        "current": {**pay(employee), "date_hired": str(employee.date_hired) if employee.date_hired else None},
        "history": history,
    }


@router.get("/{employee_id}")
def get_employee_detail(
    employee_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    # Your own record (My Profile), or Employees access.
    if not confidential.is_self(current_user, employee_id) and not _has_employees_access(
        db, current_user
    ):
        raise HTTPException(status_code=403, detail="You don't have access to this module.")

    employee = db.query(Employee).filter(Employee.id == employee_id).first()

    if not employee:
        raise HTTPException(status_code=404, detail="Employee not found")

    personal = (
        db.query(EmployeePersonalDetails).filter_by(employee_id=employee.id).first()
    )

    reference = db.query(EmployeeReference).filter_by(employee_id=employee.id).first()

    family = db.query(EmployeeFamilyDetails).filter_by(employee_id=employee.id).first()

    government = (
        db.query(EmployeeGovernmentDetails).filter_by(employee_id=employee.id).first()
    )
    bank = db.query(EmployeeBank).filter_by(employee_id=employee.id).first()

    emergency_contacts = (
        db.query(EmployeeEmergencyContact).filter_by(employee_id=employee.id).all()
    )

    education_records = (
        db.query(EmployeeEducation).filter_by(employee_id=employee.id).all()
    )

    employment_history = (
        db.query(EmployeeEmploymentHistory).filter_by(employee_id=employee.id).all()
    )

    files = (
        db.query(FileModel)
        .filter(
            FileModel.entity_type == "employee",
            FileModel.entity_id == employee.id,
        )
        .all()
    )
    latest_inactive_record = (
        db.query(EmployeeInactiveRecord)
        .filter(EmployeeInactiveRecord.employee_id == employee.id)
        .order_by(EmployeeInactiveRecord.created_at.desc())
        .first()
    )

    response = {
        "id": employee.id,
        "first_name": employee.first_name,
        "middle_name": employee.middle_name,
        "last_name": employee.last_name,
        "suffix": employee.suffix,
        "email": employee.email,
        "position": employee.position,
        "date_hired": employee.date_hired,
        "department": employee.department,
        "is_active": employee.is_active,
        "is_available": employee.is_available,
        "daily_rate": (
            float(employee.daily_rate) if employee.daily_rate is not None else None
        ),
        "monthly_basic": (
            float(employee.monthly_basic)
            if employee.monthly_basic is not None
            else None
        ),
        "monthly_allow": (
            float(employee.monthly_allow)
            if employee.monthly_allow is not None
            else None
        ),
        "employment_type": employee.employment_type,
        "payroll_type": employee.payroll_type,
        "schedule_template_id": employee.schedule_template_id,
        "allow_schedule_change": bool(employee.allow_schedule_change),
        "also_helper": bool(employee.also_helper),
        "schedule_template": (
            {
                "id": employee.schedule_template.id,
                "name": employee.schedule_template.name,
                "monday_in": employee.schedule_template.monday_in,
                "monday_out": employee.schedule_template.monday_out,
                "tuesday_in": employee.schedule_template.tuesday_in,
                "tuesday_out": employee.schedule_template.tuesday_out,
                "wednesday_in": employee.schedule_template.wednesday_in,
                "wednesday_out": employee.schedule_template.wednesday_out,
                "thursday_in": employee.schedule_template.thursday_in,
                "thursday_out": employee.schedule_template.thursday_out,
                "friday_in": employee.schedule_template.friday_in,
                "friday_out": employee.schedule_template.friday_out,
                "saturday_in": employee.schedule_template.saturday_in,
                "saturday_out": employee.schedule_template.saturday_out,
                "sunday_in": employee.schedule_template.sunday_in,
                "sunday_out": employee.schedule_template.sunday_out,
                "is_trip_based": bool(employee.schedule_template.is_trip_based),
                "work_days": employee.schedule_template.work_days,
            }
            if employee.schedule_template
            else None
        ),
        "created_by_user_id": employee.created_by_user_id,
        "created_by_name": (
            employee.created_by_user.username if employee.created_by_user else None
        ),
        "updated_by_user_id": employee.updated_by_user_id,
        "updated_by_name": (
            employee.updated_by_user.username if employee.updated_by_user else None
        ),
        "updated_at": employee.updated_at,
        "personal_details": (
            {
                "employee_id": personal.employee_id,
                "birthday": personal.birthday,
                "birthplace": personal.birthplace if personal else None,
                "civil_status": personal.civil_status if personal else None,
                "gender": personal.gender if personal else None,
                "religion": personal.religion if personal else None,
                "citizenship": personal.citizenship if personal else None,
                "height": personal.height if personal else None,
                "weight": personal.weight if personal else None,
                "language": personal.language if personal else None,
                "contact_number": personal.contact_number if personal else None,
                "current_address": personal.current_address if personal else None,
                "provincial_address": personal.provincial_address if personal else None,
            }
            if personal
            else None
        ),
        "family_details": (
            {
                "employee_id": family.employee_id,
                "spouse_name": family.spouse_name,
                "father_name": family.father_name,
                "mother_name": family.mother_name,
            }
            if family
            else None
        ),
        "government_details": (
            {
                "employee_id": government.employee_id,
                "sss_number": government.sss_number,
                "philhealth_number": government.philhealth_number,
                "pagibig_number": government.pagibig_number,
                "tin_number": government.tin_number,
            }
            if government
            else None
        ),
        "bank_details": (
            {
                "employee_id": bank.employee_id,
                "bank_type": bank.bank_type,
                "account_name": bank.account_name,
                "account_number": bank.account_number,
            }
            if bank
            else None
        ),
        "character_references": (
            {
                "employee_id": reference.employee_id,
                "name": reference.name,
                "position": reference.position,
                "contact": reference.contact,
                "address": reference.address,
            }
            if reference
            else None
        ),
        "emergency_contacts": [
            {
                "id": contact.id,
                "employee_id": contact.employee_id,
                "contact_name": contact.contact_name,
                "contact_number": contact.contact_number,
                "relationship_type": contact.relationship_type,
            }
            for contact in emergency_contacts
        ],
        "education_records": [
            {
                "id": edu.id,
                "level": edu.level,
                "institution": edu.institution,
                "degree": edu.degree,
                "year_from": edu.year_from,
                "year_to": edu.year_to,
                "skills": edu.skills,
            }
            for edu in education_records
        ],
        "employment_history": [
            {
                "id": job.id,
                "company_name": job.company_name,
                "position": job.position,
                "date_from": job.date_from,
                "date_to": job.date_to,
            }
            for job in employment_history
        ],
        "files": [
            {
                "document_type": f.document_type,
                "file_url": f.file_url,
            }
            for f in files
        ],
        # {document_type: {has_expiry, expiry_date}} (HR Dashboard expiry)
        "document_expiries": expiry_payload(
            expiry_map(db, [employee.id]).get(employee.id, {})
        ),
        "inactive_record": (
            {
                "id": latest_inactive_record.id,
                "inactive_reason": latest_inactive_record.inactive_reason,
                "inactive_date": latest_inactive_record.inactive_date,
                "inactive_remarks": latest_inactive_record.inactive_remarks,
                "created_at": latest_inactive_record.created_at,
                "created_by_user_id": latest_inactive_record.created_by_user_id,
                "reactivated_at": latest_inactive_record.reactivated_at,
                "reactivated_by_user_id": latest_inactive_record.reactivated_by_user_id,
            }
            if latest_inactive_record
            else None
        ),
    }
    # Confidential data (app/services/confidential.py): bank and ID
    # numbers masked (Reveal shows them, logged); pay and personal details
    # only with their tick. Your own record is shown in full.
    access = confidential.access_flags(db, current_user, employee.id)
    if not access["is_self"]:
        response["government_details"] = confidential.mask_fields(
            response["government_details"], confidential.GOVERNMENT_FIELDS
        )
        response["bank_details"] = confidential.mask_fields(
            response["bank_details"], confidential.BANK_FIELDS
        )
    if not access["can_view_personal"]:
        response.update(
            personal_details=None,
            family_details=None,
            character_references=None,
            emergency_contacts=[],
        )
    if not (access["is_self"] or _reads_pay(db, current_user)):
        response = _strip_pay(response)
    access["can_view_pay"] = all(k in response for k in PAY_FIELDS)
    response["access"] = access

    return api_response(response)


# ==============================
# Employee Create (FULL RELATION)
# ==============================
@router.post("/", status_code=201)
async def create_employee(
    files: List[UploadFile] = File(None),
    document_types: List[str] = Form(None),
    # BASIC
    first_name: str = Form(...),
    middle_name: str = Form(None),
    suffix: str = Form(None),
    last_name: str = Form(...),
    email: str = Form(None),
    position: str = Form(...),
    department: str = Form(...),
    date_hired: str = Form(...),
    daily_rate: float = Form(None),
    monthly_basic: float = Form(None),
    monthly_allow: float = Form(None),
    employment_type: str = Form(None),
    payroll_type: str = Form(None),
    schedule_template_id: int = Form(None),
    # PERSONAL
    birthday: str = Form(None),
    birthplace: str = Form(None),
    civil_status: str = Form(None),
    gender: str = Form(None),
    # FAMILY
    spouse: str = Form(None),
    father_name: str = Form(None),
    mother_name: str = Form(None),
    # GOVERNMENT
    sss: str = Form(None),
    philhealth: str = Form(None),
    pagibig: str = Form(None),
    # EMERGENCY
    emergency_contact_name: str = Form(None),
    emergency_contact_number: str = Form(None),
    emergency_relationship: str = Form(None),
    # ARRAY FIELDS
    education_records: str = Form("[]"),
    employment_history: str = Form("[]"),
    character_references: str = Form("[]"),
    db: Session = Depends(get_db),
    current_user: User = Depends(_require_employee_editor),
):
    parsed_education = safe_json_loads(education_records, "education_records")
    parsed_employment = safe_json_loads(employment_history, "employment_history")
    parsed_references = safe_json_loads(character_references, "character_references")

    if schedule_template_id is not None:
        validate_schedule_template(
            db,
            schedule_template_id,
        )

        # if not schedule:
        #     raise HTTPException(
        #         status_code=404,
        #         detail="Schedule template not found",
        #     )

    existing_email = db.query(Employee).filter(Employee.email == email).first()

    if email:
        existing_email = db.query(Employee).filter(Employee.email == email).first()

        if existing_email:
            raise HTTPException(
                status_code=422,
                detail={"email": "Employee email already exists"},
            )
    errors = validate_employee_required_fields(
        {
            "first_name": first_name,
            "last_name": last_name,
            "department": department,
            "position": position,
            "date_hired": date_hired,
            "employment_type": employment_type,
            "payroll_type": payroll_type,
        }
    )

    if errors:
        raise HTTPException(
            status_code=422,
            detail=errors,
        )

    if department in ["CdcDriver", "CpdcDriver"]:
        if not files:
            errors["license"] = "Driver's License is required"

    employee = Employee(
        first_name=first_name,
        middle_name=middle_name,
        suffix=suffix,
        last_name=last_name,
        email=email,
        position=position,
        department=department,
        date_hired=parse_date(date_hired),
        created_by_user_id=current_user.id,
        is_active=1,
        # Pay only from a superadmin.
        daily_rate=daily_rate if _sees_pay(current_user) else None,
        monthly_basic=monthly_basic if _sees_pay(current_user) else None,
        monthly_allow=monthly_allow if _sees_pay(current_user) else None,
        employment_type=employment_type,
        payroll_type=payroll_type,
        schedule_template_id=schedule_template_id,
    )

    db.add(employee)
    db.flush()

    # PERSONAL
    db.add(
        EmployeePersonalDetails(
            employee_id=employee.id,
            birthday=parse_date(birthday),
            birthplace=birthplace,
            civil_status=civil_status,
            gender=gender,
        )
    )

    # FAMILY
    db.add(
        EmployeeFamilyDetails(
            employee_id=employee.id,
            spouse_name=spouse,
            father_name=father_name,
            mother_name=mother_name,
        )
    )

    # GOVERNMENT
    db.add(
        EmployeeGovernmentDetails(
            employee_id=employee.id,
            sss_number=sss,
            philhealth_number=philhealth,
            pagibig_number=pagibig,
        )
    )

    # EMERGENCY
    if emergency_contact_name:
        db.add(
            EmployeeEmergencyContact(
                employee_id=employee.id,
                contact_name=emergency_contact_name,
                contact_number=emergency_contact_number,
                relationship_type=emergency_relationship,
            )
        )

    # CHARACTER REFERENCES
    for ref in parsed_references[:3]:
        if not any(
            [
                ref.get("name"),
                ref.get("position"),
                ref.get("contact"),
                ref.get("address"),
            ]
        ):
            continue

        db.add(
            EmployeeReference(
                employee_id=employee.id,
                name=ref.get("name"),
                position=ref.get("position"),
                contact=ref.get("contact"),
                address=ref.get("address"),
            )
        )

    # EDUCATION
    for edu in parsed_education:
        if not any(
            [
                edu.get("level"),
                edu.get("institution"),
                edu.get("degree"),
                edu.get("year_from"),
                edu.get("year_to"),
                edu.get("skills"),
            ]
        ):
            continue

        db.add(
            EmployeeEducation(
                employee_id=employee.id,
                level=edu.get("level"),
                institution=edu.get("institution"),
                degree=edu.get("degree"),
                year_from=edu.get("year_from"),
                year_to=edu.get("year_to"),
                skills=edu.get("skills"),
            )
        )

    # EMPLOYMENT HISTORY
    for job in parsed_employment:
        if not any(
            [
                job.get("company_name"),
                job.get("position"),
                job.get("date_from"),
                job.get("date_to"),
            ]
        ):
            continue

        db.add(
            EmployeeEmploymentHistory(
                employee_id=employee.id,
                company_name=job.get("company_name"),
                position=job.get("position"),
                date_from=parse_date(job.get("date_from")),
                date_to=parse_date(job.get("date_to")),
            )
        )

    # FILES
    file_service = FileService()

    if files and document_types:
        if len(files) != len(document_types):
            raise HTTPException(
                status_code=400,
                detail="Files and document types mismatch",
            )

        for file, doc_type in zip(files, document_types):
            file_url = file_service.upload(file, f"employees/{employee.id}")

            # Upload history (Employment Files -> click a tile). Separate
            # entity so the single "current" row per type stays as is.
            db.add(
                FileModel(
                    entity_type=FILE_HISTORY_ENTITY,
                    entity_id=employee.id,
                    document_type=doc_type,
                    file_url=file_url,
                    uploaded_by=current_user.id,
                )
            )

            existing = (
                db.query(FileModel)
                .filter_by(
                    entity_type="employee",
                    entity_id=employee.id,
                    document_type=doc_type,
                )
                .first()
            )

            if existing:
                existing.file_url = file_url
            else:
                db.add(
                    FileModel(
                        entity_type="employee",
                        entity_id=employee.id,
                        document_type=doc_type,
                        file_url=file_url,
                        uploaded_by=current_user.id,
                    )
                )

    db.commit()

    return api_response({"message": "Employee created successfully"})


# ==============================
# Employee Update (Keep Active)
# ==============================
@router.patch("/{employee_id}")
async def patch_employee(
    employee_id: int,
    files: List[UploadFile] = File(None),
    document_types: List[str] = Form(None),
    # BASIC
    first_name: str = Form(None),
    middle_name: str = Form(None),
    last_name: str = Form(None),
    suffix: str = Form(None),
    email: str = Form(None),
    position: str = Form(None),
    department: str = Form(None),
    date_hired: str = Form(None),
    is_active: int = Form(None),
    daily_rate: float = Form(None),
    monthly_basic: float = Form(None),
    monthly_allow: float = Form(None),
    employment_type: str = Form(None),
    payroll_type: str = Form(None),
    schedule_template_id: int = Form(None),
    # May request schedule changes (a different time on a day): "1"/"0".
    allow_schedule_change: str = Form(None),
    # Also works as helper (Trip Dispatch): "Yes"/"No".
    also_helper: str = Form(None),
    # INACTIVE DETAILS
    inactive_reason: str = Form(None),
    inactive_date: str = Form(None),
    inactive_remarks: str = Form(None),
    # PERSONAL
    birthday: str = Form(None),
    birthplace: str = Form(None),
    civil_status: str = Form(None),
    gender: str = Form(None),
    religion: str = Form(None),
    citizenship: str = Form(None),
    height: str = Form(None),
    weight: str = Form(None),
    language: str = Form(None),
    contact_number: str = Form(None),
    current_address: str = Form(None),
    provincial_address: str = Form(None),
    # FAMILY
    spouse: str = Form(None),
    father_name: str = Form(None),
    mother_name: str = Form(None),
    # OLD SINGLE REFERENCE FIELDS
    reference_name: str = Form(None),
    reference_contact: str = Form(None),
    reference_address: str = Form(None),
    reference_position: str = Form(None),
    # GOVERNMENT
    sss: str = Form(None),
    philhealth: str = Form(None),
    pagibig: str = Form(None),
    tin: str = Form(None),
    # BANK
    bank_type: str = Form(None),
    account_name: str = Form(None),
    account_number: str = Form(None),
    # EMERGENCY
    emergency_contact_name: str = Form(None),
    emergency_contact_number: str = Form(None),
    emergency_relationship: str = Form(None),
    # ARRAY FIELDS
    education_records: str = Form(None),
    employment_history: str = Form(None),
    character_references: str = Form(None),
    # JSON {document_type: {has_expiry, expiry_date}} (Employment Files)
    document_expiries: str = Form(None),
    db: Session = Depends(get_db),
    current_user: User = Depends(_require_employee_editor),
):
    employee = db.query(Employee).filter(Employee.id == employee_id).first()

    if not employee:
        raise HTTPException(status_code=404, detail="Employee not found")

    # Confidential data (app/services/confidential.py): a screen without
    # the personal-data tick didn't show those fields, so what it sends
    # back is ignored; masked bank / ID numbers ("••••1234") too.
    if not confidential.access_flags(db, current_user, employee.id)["can_view_personal"]:
        birthday = birthplace = civil_status = gender = religion = None
        citizenship = language = None
        height = weight = contact_number = current_address = provincial_address = None
        spouse = father_name = mother_name = None
        reference_name = reference_contact = reference_address = reference_position = None
        character_references = None
        emergency_contact_name = emergency_contact_number = emergency_relationship = None
    sss, philhealth, pagibig, tin = (
        confidential.unmasked(v) for v in (sss, philhealth, pagibig, tin)
    )
    account_name = confidential.unmasked(account_name)
    account_number = confidential.unmasked(account_number)

    if document_expiries:
        try:
            parsed_expiries = json.loads(document_expiries)
        except ValueError:
            raise HTTPException(status_code=400, detail="Invalid document expiries")
        if isinstance(parsed_expiries, dict):
            save_expiries(db, employee.id, parsed_expiries, current_user.id)

    previous_is_active = employee.is_active

    # ==============================
    # BASIC INFO
    # ==============================
    if first_name is not None:
        employee.first_name = first_name
    if middle_name is not None:
        employee.middle_name = middle_name
    if last_name is not None:
        employee.last_name = last_name
    if suffix is not None:
        employee.suffix = suffix
    if email is not None:
        if email.strip():
            existing_email = (
                db.query(Employee)
                .filter(
                    Employee.email == email,
                    Employee.id != employee.id,
                )
                .first()
            )

            if existing_email:
                raise HTTPException(
                    status_code=422,
                    detail={"email": "Employee email already exists"},
                )

            employee.email = email
        else:
            employee.email = None

        # The 201 email is the source of truth: the employee's login
        # account(s) use the same email (password reset links go there).
        # Placeholders like "N/A" stay on the 201 only -- the account gets
        # no email.
        from app.utils.email_check import valid_email

        account_email = valid_email(employee.email)
        linked_users = db.query(User).filter(User.employee_id == employee.id).all()
        if account_email:
            taken = (
                db.query(User.id)
                .filter(
                    User.email == account_email,
                    # Any account not linked to this employee.
                    (User.employee_id.is_(None)) | (User.employee_id != employee.id),
                )
                .first()
            )
            if taken:
                raise HTTPException(
                    status_code=422,
                    detail={"email": "Another user account already uses this email"},
                )
        for linked_user in linked_users:
            linked_user.email = account_email

    # Department, position, pay type and rates change only through Work
    # History -> Record a change (effective date + reason). The 201 form
    # still sends them; same value = fine, a different one is refused.
    from app.services.job_history import snapshot, snapshot_equal

    if not _sees_pay(current_user):
        daily_rate = monthly_basic = monthly_allow = None
    sent = {
        "department": department,
        "position": position,
        "employment_type": employment_type,
        "payroll_type": payroll_type,
        "daily_rate": daily_rate,
        "monthly_basic": monthly_basic,
        "monthly_allow": monthly_allow,
        "schedule_template_id": schedule_template_id,
    }
    current = snapshot(employee)
    wanted = {**current, **{k: v for k, v in sent.items() if v is not None}}
    if not snapshot_equal(current, wanted):
        raise HTTPException(
            status_code=400,
            detail=(
                "Department, position, pay type, rates and work schedule are changed "
                "in Work History -> Record a change (with an effective date)."
            ),
        )
    position = department = daily_rate = monthly_basic = monthly_allow = None
    employment_type = payroll_type = schedule_template_id = None

    if monthly_basic is not None:
        employee.monthly_basic = monthly_basic

    if monthly_allow is not None:
        employee.monthly_allow = monthly_allow

    if employment_type is not None:
        employee.employment_type = employment_type

    if payroll_type is not None:
        employee.payroll_type = payroll_type

    if schedule_template_id is not None:
        validate_schedule_template(
            db,
            schedule_template_id,
        )

        employee.schedule_template_id = schedule_template_id

    if date_hired:
        employee.date_hired = parse_date(date_hired)

    if allow_schedule_change is not None and allow_schedule_change != "":
        employee.allow_schedule_change = str(allow_schedule_change).lower() in ("1", "true", "yes")
    if also_helper is not None and also_helper != "":
        employee.also_helper = str(also_helper).lower() in ("1", "true", "yes")

    if is_active is not None:
        employee.is_active = is_active

    # ==============================
    # INACTIVE / REACTIVATE LOGIC
    # ==============================
    if is_active is not None:
        if previous_is_active == 1 and is_active == 0:
            if not inactive_reason:
                raise HTTPException(
                    status_code=400,
                    detail="inactive_reason is required when setting employee inactive",
                )

            if not inactive_date:
                raise HTTPException(
                    status_code=400,
                    detail="inactive_date is required when setting employee inactive",
                )

            db.add(
                EmployeeInactiveRecord(
                    employee_id=employee.id,
                    inactive_reason=inactive_reason,
                    inactive_date=parse_date(inactive_date),
                    inactive_remarks=inactive_remarks,
                    created_by_user_id=current_user.id,
                )
            )

        elif previous_is_active == 0 and is_active == 1:
            latest_inactive = (
                db.query(EmployeeInactiveRecord)
                .filter(
                    EmployeeInactiveRecord.employee_id == employee.id,
                    EmployeeInactiveRecord.reactivated_at.is_(None),
                )
                .order_by(EmployeeInactiveRecord.created_at.desc())
                .first()
            )

            if latest_inactive:
                latest_inactive.reactivated_at = datetime.utcnow()
                latest_inactive.reactivated_by_user_id = current_user.id

        # Their login follows: inactive employee = inactive account.
        if previous_is_active != is_active:
            sync_users_with_employee(
                db,
                employee,
                changed_by_user_id=current_user.id,
                reason=(
                    f"Employee set inactive: {inactive_reason}"
                    + (f" ({inactive_remarks})" if inactive_remarks else "")
                    if is_active == 0
                    else "Employee reactivated."
                ),
            )

    employee.updated_by_user_id = current_user.id
    employee.updated_at = datetime.utcnow()

    # ==============================
    # PERSONAL UPSERT
    # ==============================
    personal = (
        db.query(EmployeePersonalDetails).filter_by(employee_id=employee.id).first()
    )

    if not personal:
        personal = EmployeePersonalDetails(employee_id=employee.id)
        db.add(personal)

    if birthday:
        personal.birthday = parse_date(birthday)
    if birthplace is not None:
        personal.birthplace = birthplace
    if civil_status is not None:
        personal.civil_status = civil_status
    if gender is not None:
        personal.gender = gender
    if religion is not None:
        personal.religion = religion
    if citizenship is not None:
        personal.citizenship = citizenship
    if height is not None:
        personal.height = height
    if weight is not None:
        personal.weight = weight
    if language is not None:
        personal.language = language
    if contact_number is not None:
        personal.contact_number = contact_number
    if current_address is not None:
        personal.current_address = current_address
    if provincial_address is not None:
        personal.provincial_address = provincial_address

    # ==============================
    # FAMILY UPSERT
    # ==============================
    family = db.query(EmployeeFamilyDetails).filter_by(employee_id=employee.id).first()

    if not family:
        family = EmployeeFamilyDetails(employee_id=employee.id)
        db.add(family)

    if spouse is not None:
        family.spouse_name = spouse
    if father_name is not None:
        family.father_name = father_name
    if mother_name is not None:
        family.mother_name = mother_name

    # ==============================
    # CHARACTER REFERENCES REPLACE
    # Accepts:
    # []                    valid empty
    # {}                    valid empty
    # [{...}]               valid list
    # {"name": "..."}       valid single object
    # ==============================
    if character_references is not None:
        parsed_references = safe_json_loads(
            character_references,
            "character_references",
        )

        if isinstance(parsed_references, dict):
            if not any(parsed_references.values()):
                parsed_references = []
            else:
                parsed_references = [parsed_references]

        if not isinstance(parsed_references, list):
            raise HTTPException(
                status_code=400,
                detail="character_references must be a list or object",
            )

        db.query(EmployeeReference).filter_by(employee_id=employee.id).delete()

        for ref in parsed_references[:3]:
            if not isinstance(ref, dict):
                continue

            if not any(
                [
                    ref.get("name"),
                    ref.get("position"),
                    ref.get("contact"),
                    ref.get("address"),
                ]
            ):
                continue

            db.add(
                EmployeeReference(
                    employee_id=employee.id,
                    name=ref.get("name"),
                    position=ref.get("position"),
                    contact=ref.get("contact"),
                    address=ref.get("address"),
                )
            )

    # ==============================
    # OLD SINGLE REFERENCE FIELDS
    # ==============================
    elif any(
        field is not None
        for field in [
            reference_name,
            reference_contact,
            reference_address,
            reference_position,
        ]
    ):
        db.query(EmployeeReference).filter_by(employee_id=employee.id).delete()

        if any(
            [
                reference_name,
                reference_contact,
                reference_address,
                reference_position,
            ]
        ):
            db.add(
                EmployeeReference(
                    employee_id=employee.id,
                    name=reference_name,
                    position=reference_position,
                    contact=reference_contact,
                    address=reference_address,
                )
            )

    # ==============================
    # GOVERNMENT UPSERT
    # ==============================
    gov = db.query(EmployeeGovernmentDetails).filter_by(employee_id=employee.id).first()

    if not gov:
        gov = EmployeeGovernmentDetails(employee_id=employee.id)
        db.add(gov)

    from app.services import gov_number_log

    gov_before = gov_number_log.snapshot(gov)
    if sss is not None:
        gov.sss_number = sss
    if philhealth is not None:
        gov.philhealth_number = philhealth
    if pagibig is not None:
        gov.pagibig_number = pagibig
    if tin is not None:
        gov.tin_number = tin
    gov_number_log.record(db, employee.id, gov_before, gov, current_user, "Employee Details")

    # ==============================
    # BANK UPSERT
    # ==============================
    bank = db.query(EmployeeBank).filter_by(employee_id=employee.id).first()

    if not bank:
        bank = EmployeeBank(employee_id=employee.id)
        db.add(bank)

    if bank_type is not None:
        bank.bank_type = bank_type
    if account_name is not None:
        bank.account_name = account_name
    if account_number is not None:
        bank.account_number = account_number

    # ==============================
    # EMERGENCY REPLACE
    # ==============================
    if emergency_contact_name is not None:
        db.query(EmployeeEmergencyContact).filter_by(employee_id=employee.id).delete()

        if emergency_contact_name != "":
            db.add(
                EmployeeEmergencyContact(
                    employee_id=employee.id,
                    contact_name=emergency_contact_name,
                    contact_number=emergency_contact_number,
                    relationship_type=emergency_relationship,
                )
            )

    # ==============================
    # EDUCATION REPLACE
    # ==============================
    if education_records is not None:
        parsed_education = safe_json_loads(education_records, "education_records")

        if isinstance(parsed_education, dict):
            parsed_education = (
                [parsed_education] if any(parsed_education.values()) else []
            )

        if not isinstance(parsed_education, list):
            raise HTTPException(
                status_code=400,
                detail="education_records must be a list",
            )

        db.query(EmployeeEducation).filter_by(employee_id=employee.id).delete()

        for edu in parsed_education:
            if not isinstance(edu, dict):
                continue

            if not any(
                [
                    edu.get("level"),
                    edu.get("institution"),
                    edu.get("degree"),
                    edu.get("year_from"),
                    edu.get("year_to"),
                    edu.get("skills"),
                ]
            ):
                continue

            db.add(
                EmployeeEducation(
                    employee_id=employee.id,
                    level=edu.get("level"),
                    institution=edu.get("institution"),
                    degree=edu.get("degree"),
                    year_from=edu.get("year_from"),
                    year_to=edu.get("year_to"),
                    skills=edu.get("skills"),
                )
            )

    # ==============================
    # EMPLOYMENT HISTORY REPLACE
    # ==============================
    if employment_history is not None:
        parsed_employment = safe_json_loads(employment_history, "employment_history")

        if isinstance(parsed_employment, dict):
            parsed_employment = (
                [parsed_employment] if any(parsed_employment.values()) else []
            )

        if not isinstance(parsed_employment, list):
            raise HTTPException(
                status_code=400,
                detail="employment_history must be a list",
            )

        db.query(EmployeeEmploymentHistory).filter_by(employee_id=employee.id).delete()

        for job in parsed_employment:
            if not isinstance(job, dict):
                continue

            if not any(
                [
                    job.get("company_name"),
                    job.get("position"),
                    job.get("date_from"),
                    job.get("date_to"),
                ]
            ):
                continue

            db.add(
                EmployeeEmploymentHistory(
                    employee_id=employee.id,
                    company_name=job.get("company_name"),
                    position=job.get("position"),
                    date_from=parse_date(job.get("date_from")),
                    date_to=parse_date(job.get("date_to")),
                )
            )

    # ==============================
    # FILE UPSERT
    # ==============================
    file_service = FileService()

    ALLOWED_DOCUMENT_TYPES = {
        "PROFILE_IMAGE",
        "CV",
        "CONTRACT",
        "NBI_CLEARANCE",
        "BRGY_CLEARANCE",
        "COMPANY_ID",
        "ACCOUNT_NUMBER",
        "ACCOUNTABILITY",
        "ID_FILE",
        "LICENSE",
        # Drivers: back of the license and police clearance.
        "LICENSE_BACK",
        "POLICE_CLEARANCE",
        "HEALTHCARD",
        "XRAY",
        "SSS",
        "PAGIBIG",
        "PHILHEALTH",
        "NC3",
        "DEFENSIVE_DRIVING",
    }

    if files and document_types:
        if len(files) != len(document_types):
            raise HTTPException(
                status_code=400,
                detail="Files and document types mismatch",
            )

        for file, doc_type in zip(files, document_types):
            if doc_type not in ALLOWED_DOCUMENT_TYPES:
                raise HTTPException(
                    status_code=400,
                    detail=f"Unsupported document type: {doc_type}",
                )

            file_url = file_service.upload(file, f"employees/{employee.id}")

            # Upload history (Employment Files -> click a tile). Separate
            # entity so the single "current" row per type stays as is.
            db.add(
                FileModel(
                    entity_type=FILE_HISTORY_ENTITY,
                    entity_id=employee.id,
                    document_type=doc_type,
                    file_url=file_url,
                    uploaded_by=current_user.id,
                )
            )

            existing = (
                db.query(FileModel)
                .filter_by(
                    entity_type="employee",
                    entity_id=employee.id,
                    document_type=doc_type,
                )
                .first()
            )

            if existing:
                existing.file_url = file_url
                existing.uploaded_by = current_user.id
            else:
                db.add(
                    FileModel(
                        entity_type="employee",
                        entity_id=employee.id,
                        document_type=doc_type,
                        file_url=file_url,
                        uploaded_by=current_user.id,
                    )
                )

    db.commit()

    return api_response({"message": "Employee updated successfully"})


# ==============================
# Employment Files: upload history of one document type
# ==============================
@router.get("/{employee_id}/files/history")
def get_employee_file_history(
    employee_id: int,
    document_type: str = Query(...),
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    employee = db.query(Employee).filter(Employee.id == employee_id).first()
    if not employee:
        raise HTTPException(status_code=404, detail="Employee not found")

    current = (
        db.query(FileModel)
        .filter_by(entity_type="employee", entity_id=employee.id, document_type=document_type)
        .first()
    )
    rows = (
        db.query(FileModel)
        .filter_by(
            entity_type=FILE_HISTORY_ENTITY,
            entity_id=employee.id,
            document_type=document_type,
        )
        .order_by(FileModel.id.desc())
        .all()
    )
    entries = [(r.id, r.file_url, r.uploaded_by, r.created_at) for r in rows]
    # Uploaded before history was kept: show the current file as the oldest.
    if current and current.file_url not in {r.file_url for r in rows}:
        entries.append((current.id, current.file_url, current.uploaded_by, current.created_at))

    user_ids = {e[2] for e in entries if e[2]}
    names = (
        {u.id: u.username for u in db.query(User).filter(User.id.in_(user_ids)).all()}
        if user_ids
        else {}
    )
    return api_response(
        {
            "document_type": document_type,
            "items": [
                {
                    "id": file_id,
                    "file_url": url,
                    "uploaded_by": names.get(uploader),
                    "uploaded_at": created.isoformat() + "+00:00" if created else None,
                    "is_current": bool(current and url == current.file_url),
                }
                for file_id, url, uploader, created in entries
            ],
        }
    )


# ==============================
# Employee Soft Delete
# ==============================
@router.delete("/{employee_id}")
def delete_employee(
    employee_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(_require_employee_editor),
):
    employee = db.query(Employee).filter(Employee.id == employee_id).first()

    if not employee:
        raise HTTPException(status_code=404, detail="Employee not found")

    if employee.is_active == 0:
        raise HTTPException(status_code=400, detail="Already inactive")

    employee.is_active = 0
    sync_users_with_employee(db, employee, changed_by_user_id=current_user.id)
    db.commit()

    return api_response({"message": "Employee deactivated"})


# CV PARSER
@router.post("/parse-cv")
async def parse_cv_endpoint(
    file: UploadFile = File(...),
    current_user: User = Depends(_require_employee_editor),
):
    if not file.filename.endswith(".pdf"):
        return {"error": "Only PDF files supported for now"}

    parsed_data = parse_cv(file.file)

    return api_response(parsed_data)


# ==============================
# Separation details (inactive employees): date clearance completed and
# the scanned resignation letter, clearance and waiver & quitclaim, kept
# on the latest inactive record (shown in the 201's Inactive Employee
# Details). Files: entity_type "employee_separation", entity_id = record.
# ==============================
SEPARATION_ENTITY = "employee_separation"
SEPARATION_DOCUMENTS = {
    "RESIGNATION_LETTER": "Resignation letter",
    "CLEARANCE": "Clearance",
    "WAIVER_QUITCLAIM": "Waiver and quitclaim",
}


def _latest_inactive_record(db: Session, employee_id: int):
    employee = db.query(Employee).filter(Employee.id == employee_id).first()
    if not employee:
        raise HTTPException(status_code=404, detail="Employee not found")
    if employee.is_active == 1:
        raise HTTPException(
            status_code=400, detail="Separation details are for inactive employees."
        )
    record = (
        db.query(EmployeeInactiveRecord)
        .filter(EmployeeInactiveRecord.employee_id == employee_id)
        .order_by(EmployeeInactiveRecord.created_at.desc())
        .first()
    )
    if not record:
        raise HTTPException(
            status_code=404, detail="This employee has no inactive record."
        )
    return record


def _separation_payload(db: Session, record) -> dict:
    files = (
        db.query(FileModel)
        .filter(
            FileModel.entity_type == SEPARATION_ENTITY,
            FileModel.entity_id == record.id,
        )
        .order_by(FileModel.id.asc())
        .all()
    )
    return {
        "inactive_record_id": record.id,
        "inactive_reason": record.inactive_reason,
        "inactive_date": record.inactive_date,
        "clearance_completed_date": record.clearance_completed_date,
        "document_types": [
            {"key": key, "label": label} for key, label in SEPARATION_DOCUMENTS.items()
        ],
        "documents": [
            {
                "id": f.id,
                "document_type": f.document_type,
                "file_url": f.file_url,
                "uploaded_at": f.created_at,
            }
            for f in files
        ],
    }


@router.get("/{employee_id}/separation")
def get_separation_details(
    employee_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(_require_employee_editor),
):
    return _separation_payload(db, _latest_inactive_record(db, employee_id))


@router.patch("/{employee_id}/separation")
def save_separation_details(
    employee_id: int,
    # "" clears it.
    clearance_completed_date: str = Form(""),
    db: Session = Depends(get_db),
    current_user: User = Depends(_require_employee_editor),
):
    record = _latest_inactive_record(db, employee_id)
    value = (clearance_completed_date or "").strip()
    if value:
        try:
            day = parse_date(value)
        except ValueError:
            raise HTTPException(status_code=400, detail="Use a date like 2026-10-14.")
        if record.inactive_date and day < record.inactive_date:
            raise HTTPException(
                status_code=400,
                detail="Clearance can't be completed before the inactive date.",
            )
        record.clearance_completed_date = day
    else:
        record.clearance_completed_date = None
    db.commit()
    return _separation_payload(db, record)


@router.post("/{employee_id}/separation/documents")
def upload_separation_document(
    employee_id: int,
    document_type: str = Form(...),
    file: UploadFile = File(...),
    db: Session = Depends(get_db),
    current_user: User = Depends(_require_employee_editor),
):
    record = _latest_inactive_record(db, employee_id)
    if document_type not in SEPARATION_DOCUMENTS:
        raise HTTPException(status_code=400, detail="Unknown document type.")
    content_type = file.content_type or ""
    if not (content_type.startswith("image/") or content_type == "application/pdf"):
        raise HTTPException(status_code=400, detail="Upload an image or a PDF.")
    url = FileService().upload(
        file, f"employees/{employee_id}/separation/{document_type.lower()}"
    )
    db.add(
        FileModel(
            entity_type=SEPARATION_ENTITY,
            entity_id=record.id,
            document_type=document_type,
            file_url=url,
            uploaded_by=current_user.id,
        )
    )
    db.commit()
    return _separation_payload(db, record)


@router.delete("/{employee_id}/separation/documents/{file_id}")
def delete_separation_document(
    employee_id: int,
    file_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(_require_employee_editor),
):
    record = _latest_inactive_record(db, employee_id)
    document = (
        db.query(FileModel)
        .filter(
            FileModel.id == file_id,
            FileModel.entity_type == SEPARATION_ENTITY,
            FileModel.entity_id == record.id,
        )
        .first()
    )
    if not document:
        raise HTTPException(status_code=404, detail="Document not found.")
    db.delete(document)
    db.commit()
    return _separation_payload(db, record)



# ==============================
# Work History (internal): department / position / pay changes with an
# effective date -- app/services/job_history.py.
# ==============================
from pydantic import BaseModel as _BaseModel  # noqa: E402

from app.models.employee_job_change import EmployeeJobChange  # noqa: E402
from app.services import job_history  # noqa: E402


class JobChangeIn(_BaseModel):
    effective_date: str
    reason: str
    department: str | None = None
    position: str | None = None
    employment_type: str | None = None
    payroll_type: str | None = None
    daily_rate: float | None = None
    monthly_basic: float | None = None
    monthly_allow: float | None = None
    schedule_template_id: int | None = None
    # Someone who doesn't see rates asks the HR approver to fill a new rate.
    pay_change: bool = False


def _job_row(row: EmployeeJobChange) -> dict:
    requested = job_history.requested_of(row)
    return {
        "id": row.id,
        "effective_date": row.effective_date.isoformat(),
        "kind": row.kind,
        "status": row.status,
        **job_history.snapshot(row),
        "schedule_template_name": row.schedule_template.name if row.schedule_template else None,
        "reason": row.reason,
        "pay_change": bool(requested.get("pay_change")),
        "created_by": row.created_by.username if row.created_by else None,
        "created_by_user_id": row.created_by_user_id,
        "created_at": row.created_at.isoformat() + "Z" if row.created_at else None,
        "approved_by": row.approved_by.username if row.approved_by else None,
        "approved_at": row.approved_at.isoformat() + "Z" if row.approved_at else None,
        "decision_note": row.decision_note,
    }


def _history_payload(db: Session, employee: Employee, user: User | None = None) -> dict:
    from app.services import hr_approvals

    rows = (
        db.query(EmployeeJobChange)
        .filter(EmployeeJobChange.employee_id == employee.id)
        .order_by(EmployeeJobChange.effective_date.desc(), EmployeeJobChange.id.desc())
        .all()
    )
    # Rates: superadmin; the HR approver too, except the Admin department.
    sees_rates = hr_approvals.can_set_rate(db, user, employee.department)

    def shown(data: dict) -> dict:
        return data if sees_rates else _without_pay(data, user, db)

    return {
        "employee_id": employee.id,
        "today": job_history.today_ph().isoformat(),
        "current": shown(job_history.snapshot(employee)),
        "changes": [shown(_job_row(r)) for r in rows],
        "can_approve": hr_approvals.is_approver(db, user),
        "can_set_rate": sees_rates,
    }


def _employee_or_404(db: Session, employee_id: int) -> Employee:
    employee = db.query(Employee).filter(Employee.id == employee_id).first()
    if not employee:
        raise HTTPException(status_code=404, detail="Employee not found")
    return employee


@router.get("/{employee_id}/job-history")
def get_job_history(
    employee_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(_require_employee_editor),
):
    job_history.apply_due_changes(db)
    employee = _employee_or_404(db, employee_id)
    job_history.ensure_starting_row(db, employee)
    db.commit()
    return _history_payload(db, employee, current_user)


@router.post("/{employee_id}/job-history")
def record_job_change(
    employee_id: int,
    payload: JobChangeIn,
    db: Session = Depends(get_db),
    current_user: User = Depends(_require_employee_editor),
):
    employee = _employee_or_404(db, employee_id)
    try:
        effective = parse_date(payload.effective_date)
    except ValueError:
        raise HTTPException(status_code=400, detail="Use a date like 2026-10-20.")
    if payload.schedule_template_id:
        validate_schedule_template(db, payload.schedule_template_id)
    # A negative rate can't be set -- but one already on the 201 (old data)
    # sent back unchanged doesn't block other changes.
    for field in ("daily_rate", "monthly_basic", "monthly_allow"):
        value = getattr(payload, field)
        current = getattr(employee, field)
        if value is not None and value < 0 and (current is None or float(current) != value):
            raise HTTPException(status_code=400, detail="Rates can't be negative.")
    from app.services import hr_approvals

    values = payload.model_dump(exclude={"effective_date", "reason", "pay_change"}, exclude_none=True)
    target_department = values.get("department") or employee.department
    if not hr_approvals.can_set_rate(db, current_user, employee.department, target_department):
        # Rates: superadmin, or the HR approver outside the Admin department.
        for field in PAY_FIELDS:
            values.pop(field, None)
    # Blank fields mean "unchanged" -- except the schedule, where an explicit
    # null means "no work schedule" (e.g. a driver, paid per trip).
    if "schedule_template_id" in payload.model_fields_set:
        values["schedule_template_id"] = payload.schedule_template_id
    if hr_approvals.is_approver(db, current_user):
        # The approver's own change is already approved.
        row = job_history.record_change(db, employee, values, effective, payload.reason, current_user)
        row.approved_by_user_id = current_user.id
        row.approved_at = row.created_at
    else:
        # Everyone else: waits for Fritzie / the HR approver (or a superadmin).
        job_history.submit_change(
            db, employee, values, effective, payload.reason, current_user, pay_change=payload.pay_change
        )
    employee.updated_by_user_id = current_user.id
    db.commit()
    return _history_payload(db, employee, current_user)


@router.delete("/{employee_id}/job-history/{change_id}")
def cancel_job_change(
    employee_id: int,
    change_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(_require_employee_editor),
):
    employee = _employee_or_404(db, employee_id)
    row = (
        db.query(EmployeeJobChange)
        .filter(EmployeeJobChange.id == change_id, EmployeeJobChange.employee_id == employee_id)
        .first()
    )
    if not row:
        raise HTTPException(status_code=404, detail="Change not found.")
    from app.services import hr_approvals

    if row.status == "PENDING":
        # The one who sent it can take it back; the approver rejects instead.
        if row.created_by_user_id != current_user.id and not hr_approvals.is_approver(db, current_user):
            raise HTTPException(status_code=403, detail="Only the person who sent it can take it back.")
        row.status = "CANCELLED"
        row.cancelled_at = datetime.utcnow()
        db.commit()
        return _history_payload(db, employee, current_user)
    if row.status == "REJECTED":
        raise HTTPException(status_code=400, detail="This change was rejected; there's nothing to cancel.")
    # An approved change is undone only by the HR approver (or a superadmin),
    # so pay set by them can't be removed by anyone with Employees access.
    hr_approvals.ensure_can_approve(db, current_user, row.department, employee.department, pay=False)
    if not hr_approvals.can_set_rate(db, current_user, row.department, employee.department):
        prior = job_history.state_on(db, employee, row.effective_date - timedelta(days=1))
        if any(
            job_history.snapshot_equal({f: getattr(row, f)}, {f: prior.get(f)}) is False
            for f in PAY_FIELDS
        ):
            raise HTTPException(
                status_code=403,
                detail="This change sets an Admin department rate -- only a superadmin can cancel it.",
            )
    job_history.cancel_change(db, employee, row)
    db.commit()
    return _history_payload(db, employee, current_user)
