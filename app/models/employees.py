from datetime import datetime
from sqlalchemy import (
    Boolean,
    Column,
    DateTime,
    Integer,
    String,
    Date,
    ForeignKey,
    Numeric,
    Text,
)
from sqlalchemy.orm import relationship
from app.core.database import Base
from app.models.user import User


class Employee(Base):
    __tablename__ = "tpc_employees"

    id = Column(Integer, primary_key=True, index=True)
    first_name = Column(String(50), nullable=False)
    middle_name = Column(String(50), nullable=True)
    last_name = Column(String(50), nullable=False)
    suffix = Column(String(20), nullable=True)
    email = Column(String(100), unique=True, nullable=True)
    position = Column(String(100), nullable=False)
    date_hired = Column(Date, nullable=False)
    department = Column(String(100), nullable=False)
    is_active = Column(Integer, nullable=False, default=1)
    is_available = Column(Integer, nullable=False, default=1)

    # Attendance (HRIS -> Attendance Locations): the locations this
    # employee may time in/out from (JSON list of tpc_attendance_locations
    # ids; empty = any active one), and their own minimum minutes of duty
    # (NULL = the company default, app setting attendance_min_duty_minutes).
    attendance_location_ids = Column(Text, nullable=True)
    min_duty_minutes = Column(Integer, nullable=True)

    # True once superadmin has explicitly saved this employee's module
    # access (even to an empty set) via Module Assignment -- distinguishes
    # "never configured, fall back to role defaults" from "deliberately
    # restricted to nothing" for the same empty module_keys list. See
    # app/api/employee_module_access.py.
    has_custom_module_access = Column(Boolean, nullable=False, default=False)

    # Same idea as has_custom_module_access above, but for the separate
    # mobile-app page grants (see app/models/mobile_page_access.py) --
    # kept as its own independent flag/table rather than reusing the web
    # module system, so granting/restricting web sidebar access never
    # accidentally changes what this employee sees in the mobile app,
    # or vice versa.
    has_custom_mobile_access = Column(Boolean, nullable=False, default=False)

    daily_rate = Column(Numeric(10, 2), nullable=True)
    monthly_basic = Column(Numeric(10, 2), nullable=True)
    monthly_allow = Column(Numeric(10, 2), nullable=True)
    employment_type = Column(String(20), nullable=True)
    payroll_type = Column(String(20), nullable=True)

    created_by_user_id = Column(Integer, ForeignKey("tpc_users.id"), nullable=False)
    updated_by_user_id = Column(Integer, ForeignKey("tpc_users.id"), nullable=True)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)

    # 1️⃣ One-to-one: employee may have login
    user = relationship(
        "User",
        foreign_keys=[User.employee_id],
        back_populates="employee",
        uselist=False,
    )

    # 2️⃣ Many employees created by one user
    created_by_user = relationship(
        "User", foreign_keys=[created_by_user_id], back_populates="created_employees"
    )

    updated_by_user = relationship(
        "User", foreign_keys=[updated_by_user_id], back_populates="updated_employees"
    )

    # 3️⃣ Attendance records
    attendance_records = relationship("AttendanceRecord", back_populates="employee")

    trip_assignments = relationship(
        "TripHelper", back_populates="helper", cascade="all, delete-orphan"
    )

    trips = relationship("Trip", secondary="tpc_trip_helpers", viewonly=True)

    # Extended HRIS relationships
    personal_details = relationship(
        "EmployeePersonalDetails",
        back_populates="employee",
        uselist=False,
        cascade="all, delete-orphan",
    )

    family_details = relationship(
        "EmployeeFamilyDetails",
        back_populates="employee",
        uselist=False,
        cascade="all, delete-orphan",
    )

    government_details = relationship(
        "EmployeeGovernmentDetails",
        back_populates="employee",
        uselist=False,
        cascade="all, delete-orphan",
    )

    emergency_contacts = relationship(
        "EmployeeEmergencyContact",
        back_populates="employee",
        cascade="all, delete-orphan",
    )

    education_records = relationship(
        "EmployeeEducation", back_populates="employee", cascade="all, delete-orphan"
    )

    employment_history = relationship(
        "EmployeeEmploymentHistory",
        back_populates="employee",
        cascade="all, delete-orphan",
    )

    references = relationship(
        "EmployeeReference", back_populates="employee", cascade="all, delete-orphan"
    )

    documents = relationship(
        "EmployeeDocument", back_populates="employee", cascade="all, delete-orphan"
    )

    inactive_records = relationship(
        "EmployeeInactiveRecord",
        back_populates="employee",
        cascade="all, delete-orphan",
    )

    bank_details = relationship(
        "EmployeeBank",
        back_populates="employee",
        uselist=False,
        cascade="all, delete-orphan",
    )

    overtime_approvals = relationship(
        "OvertimeApproval",
        back_populates="employee",
    )

    # May request a different time in / out for a specific day (Schedule
    # Changes, approved by their Org Chart heads) -- set on the 201.
    allow_schedule_change = Column(Boolean, nullable=False, default=False, server_default="0")

    # Not a helper by position, but sometimes goes out as one (e.g. a
    # Motorpool mechanic): listed in Trip Dispatch's helpers, and paid the
    # helper trip rate on top of their regular pay (Payroll -> Helper trips).
    also_helper = Column(Boolean, nullable=False, default=False, server_default="0")

    schedule_template_id = Column(
        Integer,
        ForeignKey("tpc_schedule_templates.id"),
        nullable=True,
    )

    schedule_template = relationship(
        "ScheduleTemplate",
        back_populates="employees",
    )

    dispatch_assignments = relationship(
        "DispatchHelper",
        back_populates="helper",
        cascade="all, delete-orphan",
    )

    leave_requests = relationship(
        "LeaveRequest",
        back_populates="employee",
        cascade="all, delete-orphan",
    )