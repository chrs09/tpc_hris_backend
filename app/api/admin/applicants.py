import secrets
from datetime import datetime, timedelta
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Form, File, UploadFile, Request
from sqlalchemy.orm import Session

from app.utils.response import api_response

from app.services.file_service import FileService
from app.services.email_service import (
    send_employment_form_email,
    send_new_account_email,
)
from app.core.database import get_db
from app.core.config import Settings
from app.core.dependencies import get_current_user, require_role_or_module
from app.models.applicant_remarks import ApplicantRemark
from app.models.applicants import Applicant
from app.models.employees import Employee
from app.models.employee_family import EmployeeFamilyDetails
from app.models.employee_government import EmployeeGovernmentDetails
from app.models.employee_emergency import EmployeeEmergencyContact
from app.models.employee_education import EmployeeEducation
from app.models.employee_employment import EmployeeEmploymentHistory
from app.models.employee_reference import EmployeeReference
from app.models.employee_bank import EmployeeBank
from app.services.onboarding_documents import (
    APPLICANT_FILE_ENTITY,
    CARRY_OVER_EXTRA,
    ONBOARDING_DOCUMENTS,
)
from app.models.files import File as FileModel
from app.models.user import User, UserRole
from app.services.user_roles import role_for_department
from app.core.security import hash_link_token, hash_password
from app.services import confidential
from app.models.employee_personal import EmployeePersonalDetails
from app.models.applicant_onboarding import ApplicantOnboarding
from app.models.applicant_education import ApplicantEducation
from app.models.applicant_references import ApplicantReference
from app.models.applicant_employment_history import ApplicantEmploymentHistory
from app.models.applicant_questions import ApplicantQuestion
from app.models.applicant_qresponse import ApplicantQResponse
from pydantic import BaseModel
from datetime import date as _date
from app.schemas.applicant import (
    ApplicantRemarkResponse,
    ApplicantStatusUpdate,
    ConvertApplicantRequest,
    OnboardingBirthdayUpdate,
)

router = APIRouter(prefix="/api/admin/applicants", tags=["Admin Applicants"])


# --- Fix & Submit -----------------------------------------------------------
# HR can submit the onboarding form for the applicant. Only the answers that
# would stop the form (missing required ones, or values the employee record
# can't hold) are editable; everything else stays as the applicant entered it.

FORM_REQUIRED = [
    # key, section, label, kind, max length
    ("first_name", "Basic Information", "First name", "text", 100),
    ("last_name", "Basic Information", "Last name", "text", 100),
    ("email", "Basic Information", "Email", "email", 150),
    ("birthday", "Personal Information", "Birthday", "date", None),
    ("contact_number", "Personal Information", "Contact number", "text", 50),
    ("current_address", "Personal Information", "Current address", "text", 255),
]


def _one_year(value) -> bool:
    text = (value or "").strip()
    return text.isdigit() and len(text) == 4


def form_problems(db: Session, applicant: Applicant, onboarding) -> list[dict]:
    problems = []
    for key, section, label, kind, _ in FORM_REQUIRED:
        value = getattr(onboarding, key, None) if onboarding else None
        if value in (None, ""):
            # Suggest what the application already has (name, email, contact).
            suggestion = getattr(applicant, key, None) if hasattr(applicant, key) else None
            problems.append({
                "key": key, "section": section, "label": label, "kind": kind,
                "current": None, "suggested": suggestion,
                "message": "Missing",
            })
    if onboarding:
        for record in (
            db.query(ApplicantEducation)
            .filter(ApplicantEducation.applicant_id == applicant.id)
            .order_by(ApplicantEducation.id)
            .all()
        ):
            school = record.level or record.institution or "School"
            for field, label in (("year_from", "Year from"), ("year_to", "Year to")):
                value = getattr(record, field)
                if not _one_year(value):
                    problems.append({
                        "key": f"education:{record.id}:{field}",
                        "section": "Education",
                        "label": f"{school} · {label}",
                        "kind": "year",
                        "current": value,
                        "suggested": None,
                        "message": "Missing" if not (value or "").strip() else "Not a single year",
                    })
    return problems


class FixAndSubmitPayload(BaseModel):
    values: dict[str, str | None] = {}

# A new hire's login role from their department (Driver / Helper /
# Employee) -- same rule as Bulk Create Accounts.
def _infer_user_role(department: str) -> UserRole:
    return role_for_department(department)


def _generate_unique_username(db: Session, last_name: str) -> str:
    base_username = (last_name or "user").strip().lower().replace(" ", "")
    username = base_username
    counter = 1
    while db.query(User).filter(User.username == username).first():
        username = f"{base_username}{counter}"
        counter += 1
    return username

ALLOWED_STATUSES = [
    "pending",
    "reviewed",
    "interview",
    "for_pooling",
    "hired",
    "rejected",
    "withdrawn",
    "no_show",
]


def get_applicant_cv_url(db: Session, applicant_id: int):
    cv = (
        db.query(FileModel)
        .filter(
            FileModel.entity_type == "applicant",
            FileModel.entity_id == applicant_id,
            FileModel.document_type == "CV",
        )
        .first()
    )
    return cv.file_url if cv else None


def get_applicant_selfie_url(db: Session, applicant_id: int):
    selfie = (
        db.query(FileModel)
        .filter(
            FileModel.entity_type == "applicant",
            FileModel.entity_id == applicant_id,
            FileModel.document_type == "SELFIE_PHOTO",
        )
        .first()
    )
    return selfie.file_url if selfie else None


def serialize_onboarding(onboarding: ApplicantOnboarding | None):
    if not onboarding:
        return None

    return {
        "id": onboarding.id,
        "applicant_id": onboarding.applicant_id,
        "first_name": onboarding.first_name,
        "middle_name": onboarding.middle_name,
        "last_name": onboarding.last_name,
        "suffix": onboarding.suffix,
        "email": onboarding.email,
        "department": onboarding.department,
        "position": onboarding.position,
        "birthday": onboarding.birthday,
        "birthplace": onboarding.birthplace,
        "gender": onboarding.gender,
        "civil_status": onboarding.civil_status,
        "religion": onboarding.religion,
        "citizenship": onboarding.citizenship,
        "height": onboarding.height,
        "weight": onboarding.weight,
        "language": onboarding.language,
        "contact_number": onboarding.contact_number,
        "current_address": onboarding.current_address,
        "provincial_address": onboarding.provincial_address,
        "spouse_name": onboarding.spouse_name,
        "father_name": onboarding.father_name,
        "mother_name": onboarding.mother_name,
        "emergency_contact_name": onboarding.emergency_contact_name,
        "emergency_contact_number": onboarding.emergency_contact_number,
        "emergency_relationship": onboarding.emergency_relationship,
        # Masked (••••1234); Reveal shows them, logged
        # (app/services/confidential.py).
        "sss": confidential.mask(onboarding.sss),
        "philhealth": confidential.mask(onboarding.philhealth),
        "pagibig": confidential.mask(onboarding.pagibig),
        "tin": confidential.mask(onboarding.tin),
        "bank_type": onboarding.bank_type,
        "account_name": confidential.mask(onboarding.account_name),
        "account_number": confidential.mask(onboarding.account_number),
        "is_submitted": bool(onboarding.is_submitted),
        "submitted_at": onboarding.submitted_at,
        "reviewed_at": onboarding.reviewed_at,
        "created_at": onboarding.created_at,
        "updated_at": onboarding.updated_at,
        "current_salary": (
            float(onboarding.current_salary) if onboarding.current_salary else None
        ),
        "expected_salary": (
            float(onboarding.expected_salary) if onboarding.expected_salary else None
        ),
        "salary_type": onboarding.salary_type,
    }


def serialize_education(records):
    return [
        {
            "id": record.id,
            "applicant_id": record.applicant_id,
            "level": record.level,
            "institution": record.institution,
            "degree": record.degree,
            "year_from": record.year_from,
            "year_to": record.year_to,
            "skills": record.skills,
        }
        for record in records
    ]


def serialize_employment(records):
    return [
        {
            "id": record.id,
            "applicant_id": record.applicant_id,
            "company_name": record.company_name,
            "position": record.position,
            "date_from": record.date_from,
            "date_to": record.date_to,
            "reason_for_leaving": record.reason_for_leaving,
            "salary_history": (
                float(record.salary_history) if record.salary_history else None
            ),
            "salary_type": record.salary_type,
        }
        for record in records
    ]


def serialize_references(records):
    return [
        {
            "id": record.id,
            "applicant_id": record.applicant_id,
            "name": record.name,
            "position": record.position,
            "address": record.address,
            "contact": record.contact,
        }
        for record in records
    ]


def serialize_questions(records):
    return [
        {
            "id": record.id,
            "question_key": record.question_key,
            "question_text": record.question_text,
            "question_type": record.question_type,
            "is_required": record.is_required,
            "sort_order": record.sort_order,
        }
        for record in records
    ]


def serialize_question_responses(records, question_map: dict[int, str]):
    return [
        {
            "id": record.id,
            "applicant_id": record.applicant_id,
            "question_id": record.question_id,
            "question_key": question_map.get(record.question_id),
            "answer_text": record.answer_text,
        }
        for record in records
    ]


def normalize_position(value: str | None) -> str:
    if not value:
        return ""
    return " ".join(value.lower().strip().split())


def infer_role_from_position(position: str | None) -> str:
    normalized = normalize_position(position)

    if "helper" in normalized:
        return "helper"

    if "driver" in normalized:
        return "driver"

    return "admin"


def filter_questions_by_position(questions, position: str | None):
    role = infer_role_from_position(position)

    if role == "helper":
        return [
            question
            for question in questions
            if question.question_key.startswith("helper_")
        ]

    if role == "driver":
        return [
            question
            for question in questions
            if not question.question_key.startswith("admin_")
            and not question.question_key.startswith("helper_")
        ]

    return [
        question for question in questions if question.question_key.startswith("admin_")
    ]


def get_remark_image_url(db: Session, remark_id: int):
    image = (
        db.query(FileModel)
        .filter(
            FileModel.entity_type == "applicant_remark",
            FileModel.entity_id == remark_id,
            FileModel.document_type == "REMARK_IMAGE",
        )
        .order_by(FileModel.created_at.desc())
        .first()
    )
    return image.file_url if image else None


def serialize_remark(db: Session, remark: ApplicantRemark):
    return {
        "id": remark.id,
        "applicant_id": remark.applicant_id,
        "status": remark.status,
        "remark": remark.remark,
        "created_at": remark.created_at,
        "created_by_user_id": remark.created_by_user_id,
        "image_url": get_remark_image_url(db, remark.id),
    }


@router.get("/")
def get_applicants(db: Session = Depends(get_db)):
    applicants = db.query(Applicant).order_by(Applicant.created_at.desc()).all()

    result = []
    for applicant in applicants:
        onboarding = (
            db.query(ApplicantOnboarding)
            .filter(ApplicantOnboarding.applicant_id == applicant.id)
            .first()
        )

        result.append(
            {
                "id": applicant.id,
                "first_name": applicant.first_name,
                "middle_name": applicant.middle_name,
                "last_name": applicant.last_name,
                "suffix": applicant.suffix,
                "email": applicant.email,
                "contact_number": applicant.contact_number,
                "position_applied": applicant.position_applied,
                "status": applicant.status,
                "created_at": applicant.created_at,
                "cv_url": get_applicant_cv_url(db, applicant.id),
                "selfie_photo_url": get_applicant_selfie_url(db, applicant.id),
                "is_converted_to_employee": applicant.is_converted_to_employee,
                "employee_id": applicant.employee_id,
                "hired_at": applicant.hired_at,
                "converted_at": applicant.converted_at,
                "onboarding_is_submitted": bool(onboarding and onboarding.is_submitted),
                "onboarding_submitted_at": (
                    onboarding.submitted_at if onboarding else None
                ),
            }
        )

    return api_response(result)


@router.get("/access-preview")
def convert_access_preview(
    request: Request,
    department: str,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """What a new hire's account would get, for Convert to Employee's
    confirmation: the role picked from the department (same rule as the
    conversion) and that role's saved defaults on Administrator -> Role
    Access (null = the built-in defaults, worked out by the page)."""
    require_role_or_module(
        roles=["admin", "superadmin", "hr"], module_key="hris.applicants"
    )(request=request, current_user=current_user, db=db)
    from app.models.role_module_default import RoleModuleDefault
    from app.services.role_defaults import serialize_row

    role = _infer_user_role(department).value
    row = db.query(RoleModuleDefault).filter(RoleModuleDefault.role == role).first()
    return {"role": role, "saved": serialize_row(row) if row else None}


@router.get("/{applicant_id}")
def get_applicant_detail(applicant_id: int, db: Session = Depends(get_db)):
    applicant = db.query(Applicant).filter(Applicant.id == applicant_id).first()

    if not applicant:
        raise HTTPException(status_code=404, detail="Applicant not found")

    remarks = (
        db.query(ApplicantRemark)
        .filter(ApplicantRemark.applicant_id == applicant_id)
        .order_by(ApplicantRemark.created_at.desc())
        .all()
    )

    onboarding = (
        db.query(ApplicantOnboarding)
        .filter(ApplicantOnboarding.applicant_id == applicant.id)
        .first()
    )

    serialized_remarks = [serialize_remark(db, remark) for remark in remarks]

    response = {
        "id": applicant.id,
        "first_name": applicant.first_name,
        "middle_name": applicant.middle_name,
        "last_name": applicant.last_name,
        "suffix": applicant.suffix,
        "email": applicant.email,
        "contact_number": applicant.contact_number,
        "position_applied": applicant.position_applied,
        "status": applicant.status,
        "created_at": applicant.created_at,
        "cv_url": get_applicant_cv_url(db, applicant.id),
        "is_converted_to_employee": applicant.is_converted_to_employee,
        "employee_id": applicant.employee_id,
        "hired_at": applicant.hired_at,
        "converted_at": applicant.converted_at,
        "onboarding_is_submitted": bool(onboarding and onboarding.is_submitted),
        "onboarding_submitted_at": (onboarding.submitted_at if onboarding else None),
        "remarks": serialized_remarks,
    }

    return api_response(response)


@router.get("/{applicant_id}/onboarding")
def get_applicant_onboarding(
    request: Request,
    applicant_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    require_role_or_module(
        roles=["admin", "superadmin", "hr"], module_key="hris.applicants"
    )(request=request, current_user=current_user, db=db)

    applicant = db.query(Applicant).filter(Applicant.id == applicant_id).first()

    if not applicant:
        raise HTTPException(status_code=404, detail="Applicant not found")

    onboarding = (
        db.query(ApplicantOnboarding)
        .filter(ApplicantOnboarding.applicant_id == applicant.id)
        .first()
    )

    if not onboarding:
        raise HTTPException(
            status_code=404,
            detail="Applicant onboarding form not found",
        )

    education_records = (
        db.query(ApplicantEducation)
        .filter(ApplicantEducation.applicant_id == applicant.id)
        .order_by(ApplicantEducation.id.asc())
        .all()
    )

    employment_history = (
        db.query(ApplicantEmploymentHistory)
        .filter(ApplicantEmploymentHistory.applicant_id == applicant.id)
        .order_by(ApplicantEmploymentHistory.id.asc())
        .all()
    )

    references = (
        db.query(ApplicantReference)
        .filter(ApplicantReference.applicant_id == applicant.id)
        .order_by(ApplicantReference.id.asc())
        .all()
    )

    all_questions = (
        db.query(ApplicantQuestion)
        .filter(ApplicantQuestion.is_active.is_(True))
        .order_by(ApplicantQuestion.sort_order.asc(), ApplicantQuestion.id.asc())
        .all()
    )

    filtered_questions = filter_questions_by_position(
        all_questions,
        applicant.position_applied,
    )

    question_responses = (
        db.query(ApplicantQResponse)
        .filter(ApplicantQResponse.applicant_id == applicant.id)
        .order_by(ApplicantQResponse.id.asc())
        .all()
    )

    question_id_to_key = {
        question.id: question.question_key for question in all_questions
    }

    return {
        "applicant": {
            "id": applicant.id,
            "first_name": applicant.first_name,
            "last_name": applicant.last_name,
            "email": applicant.email,
            "contact_number": applicant.contact_number,
            "position_applied": applicant.position_applied,
            "status": applicant.status,
            "cv_url": get_applicant_cv_url(db, applicant.id),
            "onboarding_submitted_at": applicant.onboarding_submitted_at,
            "onboarding_is_submitted": bool(onboarding.is_submitted),
        },
        "onboarding": serialize_onboarding(onboarding),
        "files": [
            {
                "document_type": f.document_type,
                "label": ONBOARDING_DOCUMENTS[f.document_type][0],
                "file_url": f.file_url,
            }
            for f in db.query(FileModel)
            .filter(
                FileModel.entity_type == APPLICANT_FILE_ENTITY,
                FileModel.entity_id == applicant.id,
                FileModel.document_type.in_(list(ONBOARDING_DOCUMENTS)),
            )
            .all()
        ],
        "education_records": serialize_education(education_records),
        "employment_history": serialize_employment(employment_history),
        "references": serialize_references(references),
        "questions": serialize_questions(filtered_questions),
        "question_responses": serialize_question_responses(
            question_responses,
            question_id_to_key,
        ),
    }


@router.patch("/{applicant_id}/onboarding/birthday")
def update_applicant_onboarding_birthday(
    request: Request,
    applicant_id: int,
    payload: OnboardingBirthdayUpdate,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Lets an admin fill in a birthday the applicant forgot on their
    onboarding form -- conversion to employee requires it (it's used to
    generate the new hire's login password), and without this, an
    otherwise-complete applicant would be permanently stuck."""
    require_role_or_module(
        roles=["admin", "superadmin", "hr"], module_key="hris.applicants"
    )(request=request, current_user=current_user, db=db)

    applicant = db.query(Applicant).filter(Applicant.id == applicant_id).first()
    if not applicant:
        raise HTTPException(status_code=404, detail="Applicant not found")

    onboarding = (
        db.query(ApplicantOnboarding)
        .filter(ApplicantOnboarding.applicant_id == applicant.id)
        .first()
    )
    if not onboarding:
        raise HTTPException(
            status_code=404,
            detail="Applicant onboarding form not found",
        )

    onboarding.birthday = payload.birthday
    db.commit()
    db.refresh(onboarding)

    return {"birthday": onboarding.birthday}


@router.patch("/{applicant_id}/status")
def update_applicant_status(
    applicant_id: int,
    payload: ApplicantStatusUpdate,
    db: Session = Depends(get_db),
):
    if payload.status not in ALLOWED_STATUSES:
        raise HTTPException(status_code=400, detail="Invalid status")

    applicant = db.query(Applicant).filter(Applicant.id == applicant_id).first()

    if not applicant:
        raise HTTPException(status_code=404, detail="Applicant not found")

    old_status = applicant.status
    applicant.status = payload.status

    if payload.status == "hired" and applicant.hired_at is None:
        applicant.hired_at = datetime.utcnow()

    if old_status == "hired" and payload.status != "hired":
        applicant.hired_at = None

    db.commit()
    db.refresh(applicant)

    return {
        "message": "Applicant status updated successfully",
        "id": applicant.id,
        "status": applicant.status,
        "hired_at": applicant.hired_at,
    }


@router.post("/{applicant_id}/remarks", response_model=ApplicantRemarkResponse)
def add_applicant_remark(
    applicant_id: int,
    remark: Optional[str] = Form(None),
    status: Optional[str] = Form(None),
    image: Optional[UploadFile] = File(None),
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    applicant = db.query(Applicant).filter(Applicant.id == applicant_id).first()

    if not applicant:
        raise HTTPException(status_code=404, detail="Applicant not found")

    cleaned_remark = remark.strip() if remark else ""

    if not cleaned_remark and not image:
        raise HTTPException(
            status_code=400,
            detail="Remark or image is required",
        )

    if image and (
        not image.content_type or not image.content_type.startswith("image/")
    ):
        raise HTTPException(status_code=400, detail="Only image files are allowed")

    new_remark = ApplicantRemark(
        applicant_id=applicant_id,
        status=status or applicant.status,
        remark=cleaned_remark if cleaned_remark else None,
        created_by_user_id=current_user.id,
    )

    db.add(new_remark)
    db.commit()
    db.refresh(new_remark)

    if image:
        file_service = FileService()
        file_url = file_service.upload(image, f"applicant_remarks/{new_remark.id}")

        db.add(
            FileModel(
                entity_type="applicant_remark",
                entity_id=new_remark.id,
                document_type="REMARK_IMAGE",
                file_url=file_url,
                uploaded_by=current_user.id,
            )
        )
        db.commit()

    return serialize_remark(db, new_remark)


@router.post("/{applicant_id}/generate-employment-form")
def generate_employment_form(
    request: Request,
    applicant_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    require_role_or_module(
        roles=["admin", "superadmin", "hr"], module_key="hris.applicants"
    )(request=request, current_user=current_user, db=db)

    applicant = db.query(Applicant).filter(Applicant.id == applicant_id).first()

    if not applicant:
        raise HTTPException(status_code=404, detail="Applicant not found")

    # The first link is made at "reviewed". Later (interview / onboarding /
    # hired, before convert) HR can get a new link to reopen a submitted
    # form for corrections. These match the public form's allow-list
    # (get_valid_applicant_by_token in app/api/public/applicant_onboarding.py).
    if applicant.status.lower() not in ("reviewed", "interview", "onboarding", "hired"):
        raise HTTPException(
            status_code=400,
            detail="Employment form can only be generated for reviewed applicants",
        )

    if applicant.is_converted_to_employee:
        raise HTTPException(
            status_code=400,
            detail="Applicant has already been converted to employee",
        )

    # A fresh random token each time this is called -- re-generating
    # invalidates any previously issued link/email for this applicant,
    # since it overwrites the stored token and its expiry.
    # Only the hash is stored; the token itself goes out in the link.
    token = secrets.token_urlsafe(32)

    applicant.onboarding_token = hash_link_token(token)
    applicant.onboarding_token_expires_at = datetime.utcnow() + timedelta(days=7)
    applicant.onboarding_link_sent_at = datetime.utcnow()

    # Reopen a submitted form: the applicant sees their saved answers,
    # edits them and submits again. Until then convert stays blocked.
    reopened = False
    onboarding = (
        db.query(ApplicantOnboarding)
        .filter(ApplicantOnboarding.applicant_id == applicant.id)
        .first()
    )
    if onboarding and onboarding.is_submitted:
        onboarding.is_submitted = False
        onboarding.submitted_at = None
        applicant.onboarding_submitted_at = None
        reopened = True

    db.commit()
    db.refresh(applicant)

    form_url = f"{Settings.FRONTEND_URL.rstrip('/')}/tytan-onboarding-form/{token}"

    # Best-effort: email the applicant their form link. This must never
    # fail the request itself -- if SMTP isn't configured yet or the send
    # errors out, HR still gets the form_url back in the response and can
    # share it manually (see email_sent in the response below).
    email_sent = False
    if applicant.email:
        email_sent = send_employment_form_email(
            to_email=applicant.email,
            applicant_name=f"{applicant.first_name} {applicant.last_name}".strip(),
            form_url=form_url,
            expires_at=applicant.onboarding_token_expires_at,
        )

    return {
        "message": "Employment form link generated successfully",
        "form_url": form_url,
        "expires_at": applicant.onboarding_token_expires_at,
        "email_sent": email_sent,
        "reopened": reopened,
    }


@router.get("/{applicant_id}/onboarding/problems")
def get_onboarding_problems(
    request: Request,
    applicant_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    require_role_or_module(
        roles=["admin", "superadmin", "hr"], module_key="hris.applicants"
    )(request=request, current_user=current_user, db=db)
    applicant = db.query(Applicant).filter(Applicant.id == applicant_id).first()
    if not applicant:
        raise HTTPException(status_code=404, detail="Applicant not found")
    onboarding = (
        db.query(ApplicantOnboarding)
        .filter(ApplicantOnboarding.applicant_id == applicant.id)
        .first()
    )
    return {
        "has_form": onboarding is not None,
        "is_submitted": bool(onboarding and onboarding.is_submitted),
        "is_converted": bool(applicant.is_converted_to_employee),
        "problems": form_problems(db, applicant, onboarding),
    }


@router.post("/{applicant_id}/onboarding/submit-for-applicant")
def submit_onboarding_for_applicant(
    request: Request,
    applicant_id: int,
    payload: FixAndSubmitPayload,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """HR submits the form for the applicant. Only answers listed as
    problems can be changed; anything else sent is ignored."""
    require_role_or_module(
        roles=["admin", "superadmin", "hr"], module_key="hris.applicants"
    )(request=request, current_user=current_user, db=db)
    applicant = db.query(Applicant).filter(Applicant.id == applicant_id).first()
    if not applicant:
        raise HTTPException(status_code=404, detail="Applicant not found")
    if applicant.is_converted_to_employee:
        raise HTTPException(status_code=400, detail="Applicant has already been converted to employee")

    onboarding = (
        db.query(ApplicantOnboarding)
        .filter(ApplicantOnboarding.applicant_id == applicant.id)
        .first()
    )
    if not onboarding:
        onboarding = ApplicantOnboarding(applicant_id=applicant.id)
        db.add(onboarding)
        db.flush()

    problems = {p["key"]: p for p in form_problems(db, applicant, onboarding)}
    limits = {key: limit for key, *_rest, limit in FORM_REQUIRED}
    values = payload.values or {}
    errors: dict[str, str] = {}
    changes: list[str] = []
    year_updates: dict[int, dict[str, str]] = {}

    for key, problem in problems.items():
        raw = values.get(key)
        text = (raw or "").strip()
        if not text:
            errors[key] = "Required."
            continue
        kind = problem["kind"]
        if kind == "year":
            if not _one_year(text):
                errors[key] = "Pick one year."
                continue
            _, record_id, field = key.split(":")
            year_updates.setdefault(int(record_id), {})[field] = text
        elif kind == "date":
            try:
                value = _date.fromisoformat(text)
            except ValueError:
                errors[key] = "Use a valid date."
                continue
            if value >= _date.today():
                errors[key] = "Must be a past date."
                continue
            onboarding.birthday = value
        else:
            if kind == "email" and "@" not in text:
                errors[key] = "Enter a valid email."
                continue
            if limits.get(key) and len(text) > limits[key]:
                errors[key] = f"Keep it under {limits[key]} characters."
                continue
            setattr(onboarding, key, text)
        changes.append(f"{problem['section']} · {problem['label']}: "
                       f"{problem['current'] or '(blank)'} -> {text}")

    for record_id, fields in year_updates.items():
        record = db.get(ApplicantEducation, record_id)
        if not record or record.applicant_id != applicant.id:
            continue
        year_from = fields.get("year_from", record.year_from)
        year_to = fields.get("year_to", record.year_to)
        if _one_year(year_from) and _one_year(year_to) and int(year_to) < int(year_from):
            errors[f"education:{record_id}:year_to"] = "Can't be before Year from."
            continue
        for field, value in fields.items():
            setattr(record, field, value)

    if errors:
        db.rollback()
        raise HTTPException(
            status_code=400,
            detail={"message": "Fix the highlighted answers.", "errors": errors},
        )

    now = datetime.utcnow()
    onboarding.is_submitted = True
    onboarding.submitted_at = now
    applicant.onboarding_submitted_at = now
    who = current_user.username or f"user #{current_user.id}"
    note = f"Onboarding form submitted by {who} for the applicant."
    if changes:
        note += " Changed: " + "; ".join(changes) + "."
    db.add(ApplicantRemark(
        applicant_id=applicant.id,
        status=applicant.status,
        remark=note,
        created_by_user_id=current_user.id,
    ))
    db.commit()
    return {"message": "Form submitted for the applicant.", "changed": changes}


@router.post("/{applicant_id}/convert-to-employee")
def convert_to_employee(
    request: Request,
    applicant_id: int,
    payload: ConvertApplicantRequest,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    require_role_or_module(
        roles=["admin", "superadmin", "hr"], module_key="hris.applicants"
    )(request=request, current_user=current_user, db=db)

    applicant = db.query(Applicant).filter(Applicant.id == applicant_id).first()

    if not applicant:
        raise HTTPException(status_code=404, detail="Applicant not found")

    if applicant.status.lower() != "hired":
        raise HTTPException(
            status_code=400,
            detail="Only hired applicants can be converted to employee",
        )

    if applicant.is_converted_to_employee:
        raise HTTPException(
            status_code=400,
            detail="Applicant has already been converted to employee",
        )

    existing_employee = (
        db.query(Employee).filter(Employee.email == applicant.email).first()
    )
    if existing_employee:
        raise HTTPException(
            status_code=400,
            detail="An employee with this email already exists",
        )

    onboarding = (
        db.query(ApplicantOnboarding)
        .filter(ApplicantOnboarding.applicant_id == applicant.id)
        .first()
    )

    if (
        not onboarding
        or not onboarding.is_submitted
        or not applicant.onboarding_submitted_at
    ):
        raise HTTPException(
            status_code=400,
            detail=(
                "The onboarding form isn't submitted yet (the applicant hasn't "
                "sent it, or it was reopened). Click Fix & Submit to submit it "
                "for them, or wait for the applicant to submit."
            ),
        )

    # Old forms took free text for school years; the employee record holds
    # 10 characters. Say which row is wrong instead of failing with a 500.
    for record in (
        db.query(ApplicantEducation)
        .filter(ApplicantEducation.applicant_id == applicant.id)
        .all()
    ):
        for label, value in (("Year from", record.year_from), ("Year to", record.year_to)):
            text = (value or "").strip()
            if text and not (text.isdigit() and len(text) == 4):
                raise HTTPException(
                    status_code=400,
                    detail=(
                        f'Education "{record.level or record.institution or "-"}": '
                        f'{label} is "{text}", not a single year. Click Fix & Submit '
                        "to correct it, then convert again."
                    ),
                )

    department = payload.department.strip() if payload.department else ""
    if not department:
        raise HTTPException(status_code=400, detail="Department is required")

    position = (
        payload.position.strip()
        if payload.position and payload.position.strip()
        else (onboarding.position or applicant.position_applied)
    )

    if not position:
        raise HTTPException(status_code=400, detail="Position is required")

    if not onboarding.birthday:
        raise HTTPException(
            status_code=400,
            detail=(
                "Applicant's birthday is missing from their onboarding form -- "
                "it's needed to generate the new employee's login password."
            ),
        )

    new_employee_email = onboarding.email or applicant.email
    if db.query(User).filter(User.email == new_employee_email).first():
        raise HTTPException(
            status_code=400,
            detail="A user account with this email already exists.",
        )

    education_records = (
        db.query(ApplicantEducation)
        .filter(ApplicantEducation.applicant_id == applicant.id)
        .order_by(ApplicantEducation.id.asc())
        .all()
    )

    employment_records = (
        db.query(ApplicantEmploymentHistory)
        .filter(ApplicantEmploymentHistory.applicant_id == applicant.id)
        .order_by(ApplicantEmploymentHistory.id.asc())
        .all()
    )

    employee_references = (
        db.query(ApplicantReference)
        .filter(ApplicantReference.applicant_id == applicant.id)
        .order_by(ApplicantReference.id.asc())
        .all()
    )

    try:
        # 1. Create base employee
        new_employee = Employee(
            first_name=onboarding.first_name or applicant.first_name,
            middle_name=onboarding.middle_name or applicant.middle_name,
            last_name=onboarding.last_name or applicant.last_name,
            suffix=onboarding.suffix or applicant.suffix,
            email=onboarding.email or applicant.email,
            position=position,
            department=department,
            is_active=1,
            is_available=1,
            created_by_user_id=current_user.id,
            date_hired=onboarding.date_hired or datetime.utcnow().date(),
        )
        db.add(new_employee)
        db.flush()  # needed to get new_employee.id

        # 2. Personal details
        personal_details = EmployeePersonalDetails(
            employee_id=new_employee.id,
            birthday=onboarding.birthday,
            birthplace=onboarding.birthplace,
            gender=onboarding.gender,
            civil_status=onboarding.civil_status,
            religion=onboarding.religion,
            citizenship=onboarding.citizenship,
            height=onboarding.height,
            weight=onboarding.weight,
            language=onboarding.language,
            contact_number=onboarding.contact_number or applicant.contact_number,
            current_address=onboarding.current_address,
            provincial_address=onboarding.provincial_address,
        )
        db.add(personal_details)

        # 3. Family details
        family_details = EmployeeFamilyDetails(
            employee_id=new_employee.id,
            spouse_name=onboarding.spouse_name,
            father_name=onboarding.father_name,
            mother_name=onboarding.mother_name,
        )
        db.add(family_details)

        # 4. Government details
        government_details = EmployeeGovernmentDetails(
            employee_id=new_employee.id,
            sss_number=onboarding.sss,
            philhealth_number=onboarding.philhealth,
            pagibig_number=onboarding.pagibig,
            tin_number=onboarding.tin,
        )
        db.add(government_details)

        # 5. Emergency contact
        if (
            onboarding.emergency_contact_name
            or onboarding.emergency_contact_number
            or onboarding.emergency_relationship
        ):
            emergency_contact = EmployeeEmergencyContact(
                employee_id=new_employee.id,
                contact_name=onboarding.emergency_contact_name,
                contact_number=onboarding.emergency_contact_number,
                relationship_type=onboarding.emergency_relationship,
            )
            db.add(emergency_contact)

        # 6. Education records
        for record in education_records:
            db.add(
                EmployeeEducation(
                    employee_id=new_employee.id,
                    level=record.level,
                    institution=record.institution,
                    degree=record.degree,
                    year_from=record.year_from,
                    year_to=record.year_to,
                    skills=record.skills,
                )
            )

        # 7. Employment history
        for record in employment_records:
            db.add(
                EmployeeEmploymentHistory(
                    employee_id=new_employee.id,
                    company_name=record.company_name,
                    position=record.position,
                    date_from=record.date_from,
                    date_to=record.date_to,
                    reason_for_leaving=record.reason_for_leaving,
                    salary_history=record.salary_history,
                    salary_type=record.salary_type,
                )
            )

        # 8. References
        for record in employee_references:
            db.add(
                EmployeeReference(
                    employee_id=new_employee.id,
                    name=record.name,
                    contact=record.contact,
                    address=record.address,
                    position=record.position,
                )
            )
        # 8b. Bank details
        if onboarding.bank_type or onboarding.account_name or onboarding.account_number:
            db.add(
                EmployeeBank(
                    employee_id=new_employee.id,
                    bank_type=onboarding.bank_type,
                    account_name=onboarding.account_name,
                    account_number=onboarding.account_number,
                )
            )

        # 8c. Documents (onboarding uploads + the application CV) ->
        # Employee 201 Employment Files. The application selfie becomes
        # the profile photo when none was uploaded.
        applicant_files = {
            f.document_type: f
            for f in db.query(FileModel)
            .filter(
                FileModel.entity_type == APPLICANT_FILE_ENTITY,
                FileModel.entity_id == applicant.id,
            )
            .all()
        }
        carry = {
            doc_type: f.file_url
            for doc_type, f in applicant_files.items()
            if doc_type in ONBOARDING_DOCUMENTS or doc_type in CARRY_OVER_EXTRA
        }
        if "PROFILE_IMAGE" not in carry and "SELFIE_PHOTO" in applicant_files:
            carry["PROFILE_IMAGE"] = applicant_files["SELFIE_PHOTO"].file_url
        for doc_type, file_url in carry.items():
            # "employee" = the current file; "employee_file_history" = its
            # upload history (see app/api/employees.py FILE_HISTORY_ENTITY).
            for entity_type in ("employee", "employee_file_history"):
                db.add(
                    FileModel(
                        entity_type=entity_type,
                        entity_id=new_employee.id,
                        document_type=doc_type,
                        file_url=file_url,
                        uploaded_by=current_user.id,
                    )
                )

        # 9. Auto-generate login credentials -- username is the employee's
        # last name (deduped with a numeric suffix if already taken), and
        # the temporary password is their birthday as MMDDYY, both pulled
        # straight from the onboarding form so there's no separate manual
        # step on the Users page for every new hire. Never forced to
        # change it on first login (must_change_password=False), matching
        # the manual-creation flow in create_user_service.
        username = _generate_unique_username(db, new_employee.last_name)
        temporary_password = onboarding.birthday.strftime("%m%d%y")

        new_user = User(
            username=username,
            email=new_employee_email,
            hashed_password=hash_password(temporary_password),
            role=_infer_user_role(department),
            employee_id=new_employee.id,
            is_active=True,
            must_change_password=False,
        )
        db.add(new_user)

        # 10. Mark applicant as converted
        applicant.is_converted_to_employee = True
        applicant.employee_id = new_employee.id
        applicant.converted_at = datetime.utcnow()

        db.commit()
        db.refresh(new_employee)
        db.refresh(new_user)

        # Email them their login (best effort -- the conversion stands even
        # if the email fails; the details are also shown to HR below).
        login_email_sent = (
            send_new_account_email(
                to_email=new_user.email,
                name=f"{new_employee.first_name or ''} {new_employee.last_name or ''}".strip(),
                username=new_user.username,
                password=temporary_password,
            )
            if new_user.email
            else False
        )

        return {
            "message": "Applicant converted to employee successfully",
            "login_email_sent": login_email_sent,
            "login_email": new_user.email,
            "employee_id": new_employee.id,
            "employee": {
                "id": new_employee.id,
                "first_name": new_employee.first_name,
                "last_name": new_employee.last_name,
                "email": new_employee.email,
                "department": new_employee.department,
                "position": new_employee.position,
            },
            "account": {
                "username": new_user.username,
                "temporary_password": temporary_password,
                "role": new_user.role.value,
            },
        }

    except Exception as e:
        db.rollback()
        raise HTTPException(
            status_code=500,
            detail=f"Failed to convert applicant to employee: {str(e)}",
        )
