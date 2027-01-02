from .employees import Employee as Employee
from .attendance import AttendanceRecord as AttendanceRecord
from .reminders import Reminder as Reminder
from .user import User as User  # if exists
from .trips import Trip as Trip  # if exists
from .trip_stops import TripStop as TripStop  # if exists
from .trip_helper import TripHelper as TripHelper  # if exists
from .notification import Notification as Notification  # if exists
from .stores import Store as Store  # if exists
from .gps_log import GPSLog as GPSLog  # if existsists
from .files import File as File  # if exists

# Applicant related models
from .employee_personal import EmployeePersonalDetails as EmployeePersonalDetails
from .employee_family import EmployeeFamilyDetails as EmployeeFamilyDetails
from .employee_emergency import EmployeeEmergencyContact as EmployeeEmergencyContact
from .employee_education import EmployeeEducation as EmployeeEducation
from .employee_employment import EmployeeEmploymentHistory as EmployeeEmploymentHistory
from .employee_reference import EmployeeReference as EmployeeReference
from .employee_government import EmployeeGovernmentDetails as EmployeeGovernmentDetails
from .employee_document import EmployeeDocument as EmployeeDocument
from .employee_bank import EmployeeBank as EmployeeBank

# Applicant related models
from .applicants import Applicant as Applicant
from .applicant_remarks import ApplicantRemark as ApplicantRemark
from .applicant_education import ApplicantEducation as ApplicantEducation
from .applicant_employment_history import (
    ApplicantEmploymentHistory as ApplicantEmploymentHistory,
)
from .applicant_references import ApplicantReference as ApplicantReference
from .applicant_onboarding import ApplicantOnboarding as ApplicantOnboarding
from .applicant_questions import ApplicantQuestion as ApplicantQuestion
from .applicant_qresponse import ApplicantQResponse as ApplicantQResponse
from .employee_inactive import EmployeeInactiveRecord as EmployeeInactiveRecord

from .overtime_approvals import OvertimeApproval as OvertimeApproval
from .overtime_approval_details import OvertimeApprovalDetail as OvertimeApprovalDetail
from .schedule_template import ScheduleTemplate as ScheduleTemplate

# Trip Module
from .TripRate import TripRateProfile as TripRateProfile
from .truck_type import TruckType as TruckType
from .vehicle_unit import VehicleUnit as VehicleUnit
from .vehicle_or_history import VehicleUnitORHistory as VehicleUnitORHistory
from .vehicle_unit_checklist import VehicleUnitChecklist as VehicleUnitChecklist

# Fleet Management
from .customer import Customer as Customer
from .customer import CustomerTier as CustomerTier
from .supplier import Supplier as Supplier
from .vehicle_maintenance import VehicleMaintenance as VehicleMaintenance

# Administrator related models
from .holiday import Holiday as Holiday
from .dispatch import Dispatch as Dispatch
from .dispatch_item import DispatchItem as DispatchItem
from .dispatch_helpers import DispatchHelper as DispatchHelper

from .holiday import Holiday as Holiday
from .payroll_deductions import PayrollDeduction as PayrollDeduction
from .payroll_cutoff_rule import PayrollCutoffRule as PayrollCutoffRule
from .payroll_group import PayrollGroup as PayrollGroup
from .payslip_release import PayslipRelease as PayslipRelease
from .incentive_program import IncentiveProgram as IncentiveProgram
from .company import Company as Company
from .incentive_run import IncentiveRun as IncentiveRun
from .incentive_run import IncentiveRunLine as IncentiveRunLine
from .incentive_report import IncentiveReport as IncentiveReport
from .incentive_report import IncentiveReportLine as IncentiveReportLine
from .trip_charge import TripCharge as TripCharge
from .trip_charge import TripChargeAllocation as TripChargeAllocation
from .trip_charge import TripChargeDeductionLog as TripChargeDeductionLog
from .trip_expense import TripExpense as TripExpense
from .trip_expense import TripExpenseLine as TripExpenseLine
from .trip_lane_budget import TripLaneBudget as TripLaneBudget
from .trip_lane_budget import TripBudgetSnapshot as TripBudgetSnapshot
from .schedule_change import ScheduleChangeRequest as ScheduleChangeRequest
from .employee_document_expiry import EmployeeDocumentExpiry as EmployeeDocumentExpiry
from .attendance_adjustment import AttendanceAdjustment as AttendanceAdjustment
from .bank import Bank as Bank
from .expense_setup import ExpenseCategory as ExpenseCategory
from .expense_setup import ExpenseCostCenter as ExpenseCostCenter
from .expense_setup import ExpenseItemChange as ExpenseItemChange
from .expense_setup import ExpenseParticular as ExpenseParticular
from .expense_setup import StockIssuance as StockIssuance
from .finance_expense import FinanceExpense as FinanceExpense
from .finance_expense_item import FinanceExpenseItem as FinanceExpenseItem
from .trip_finance_review import TripFinanceReview as TripFinanceReview
from .leave_request import LeaveRequest as LeaveRequest
from .app_setting import AppSetting as AppSetting
from .attendance_location import AttendanceLocation as AttendanceLocation
from .employee_job_change import EmployeeJobChange as EmployeeJobChange
from .store_location_change import StoreLocationChange as StoreLocationChange
from .gov_number_change import GovNumberChange as GovNumberChange
from .store_customer_tier import StoreCustomerTier as StoreCustomerTier
from .photo_seal import PhotoSeal as PhotoSeal
from .user_revision import UserRevision as UserRevision
from .overtime_approver import OvertimeApprover as OvertimeApprover
from .overtime_request import OvertimeRequest as OvertimeRequest
from .department_head import DepartmentHead as DepartmentHead
from .employee_module_access import EmployeeModuleAccess as EmployeeModuleAccess
from .role_module_default import RoleModuleDefault as RoleModuleDefault
from .mobile_page_access import MobilePageAccess as MobilePageAccess
from .cash_advance_deduction_option import (
    CashAdvanceDeductionOption as CashAdvanceDeductionOption,
)
from .cash_advance_terms import CashAdvanceTerms as CashAdvanceTerms
from .cash_advance_purpose import CashAdvancePurpose as CashAdvancePurpose
from .mobile_app_version import MobileAppVersion as MobileAppVersion
from .cash_advance_request import CashAdvanceRequest as CashAdvanceRequest
from .cash_advance_deduction_log import (
    CashAdvanceDeductionLog as CashAdvanceDeductionLog,
)
from .error_log import ErrorLog as ErrorLog
from .activity_log import ActivityLog as ActivityLog
from .trip_bypass_log import TripBypassLog as TripBypassLog
from .trip_remark import TripRemark as TripRemark
from .ticket import Ticket as Ticket
from .fuel_request import FuelRequest as FuelRequest
from .fuel_correction import FuelCorrection as FuelCorrection
from .ticket_comment import TicketComment as TicketComment
from .org_unit import OrgUnit as OrgUnit
from .trip_rate_rule import TripRateRule as TripRateRule
from .trip_rate_rule_history import TripRateRuleHistory as TripRateRuleHistory
from .payroll_run import PayrollRun as PayrollRun
from .employee_loan import EmployeeLoan as EmployeeLoan, EmployeeLoanLog as EmployeeLoanLog, EmployeeLoanPayment as EmployeeLoanPayment
from .ticket_category import TicketCategory as TicketCategory
from .attendance_alert import AttendanceAlert as AttendanceAlert
from .time_correction import TimeCorrectionRequest as TimeCorrectionRequest
from .vehicle_unit import VehicleStatusLog as VehicleStatusLog
from .trip_correction import TripCorrection as TripCorrection
from .cash_advance_correction import CashAdvanceCorrection as CashAdvanceCorrection
from .confidential_view import ConfidentialView as ConfidentialView
from .blocked_shipment import BlockedShipment as BlockedShipment
from .payroll_adjustment import PayrollAdjustmentRun as PayrollAdjustmentRun
from .payroll_adjustment import PayrollAdjustmentLine as PayrollAdjustmentLine
from .new_hire_request import NewHireRequest as NewHireRequest
from .driver_monitoring import DriverDayCheck as DriverDayCheck
from .driver_monitoring import DriverHold as DriverHold
from .driver_monitoring import DriverIncident as DriverIncident
from .trip_carry_rate import TripCarryRate as TripCarryRate
from .inventory import InvItem as InvItem
from .inventory import InvLocation as InvLocation
from .inventory import InvReceiving as InvReceiving
from .inventory import InvReceivingLine as InvReceivingLine
from .inventory import InvDoc as InvDoc
from .inventory import InvDocLine as InvDocLine
from .inventory import InvMovement as InvMovement
from .inventory import InvEmpty as InvEmpty
from .minimum_wage import MinimumWage as MinimumWage
from .closing_log import ClosingLog as ClosingLog
