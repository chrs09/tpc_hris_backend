import logging
import os
import traceback

from fastapi import FastAPI, HTTPException, Request
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, Response

from app.core.config import settings
from app.core.signed_files import SignedStaticFiles, sign_json_links
from app.services.slack_service import send_error_alert, send_response_alert
from app.services.error_log_service import log_error, get_request_user
from app.services.redaction import mask_path, redact_validation_errors
from app.api import (
    health,
    auth,
    employees,
    attendance,
    dashboard,
    reminder,
    users,
    map,
    debugger,
    leave,
    overtime_request,
    department_head,
    employee_module_access,
    mobile_page_access,
    cash_advance_request,
    cash_advance_settings,
    mobile_app_version,
    fuel_requests,
    org_chart,
    banks,
    preferences,
)
from app.api.payroll import incentive_reports as incentive_reports_api
from app.api.payroll import incentive_programs, incentive_runs, overtime_approval, payroll_cutoffs, payroll_deductions, payroll_runs, payroll_view
from app.api.payroll import payroll_adjustments
from app.api import hr_approvals as hr_approvals_api
from app.api.payroll import blocked_shipments as blocked_shipments_api
from app.api.payroll import payroll_groups
from app.api import trip_expenses
from app.api import schedule_changes
from app.api import gov_contributions
from app.api import loan_amortization
from app.api import hr_dashboard
# Registers the result-cache invalidation listeners on every session.
import app.core.cache  # noqa: F401
from app.api import schedule_template as schedule_template_router
from app.api import attendance_locations as attendance_locations_router
from app.api import attendance_requests as attendance_requests_router
from app.api import photo_verify as photo_verify_router
from app.api.driver import trips
from app.api.admin import trips as admin_trips
from app.api.admin import trip_bypass as admin_trip_bypass
from app.api.admin import trip_manual_entries as admin_trip_manual_entries
from app.api.admin import trip_charges as admin_trip_charges
from app.api.admin import driver_monitoring as admin_driver_monitoring
from app.api.admin import route_rides as admin_route_rides
from app.api.admin import cancelled_trips as admin_cancelled_trips
from app.api.admin import lane_budgets as admin_lane_budgets
from app.api.admin import delivery_summary as admin_delivery_summary
from app.api.admin import stores as stores
from app.api.admin import customer_chart as admin_customer_chart
from app.api.admin import trip_corrections as admin_trip_corrections
from app.api.admin import trip_category as admin_trip_category
from app.api.admin import trip_date as admin_trip_date
from app.api import cash_advance_corrections
from app.api.admin import origins as origins
from app.api.admin import truck_types as truck_types
from app.api.admin import dispatch as admin_dispatch
from app.api.admin import settings as admin_settings
from app.api.admin import page_titles
from app.api.admin import navigation_layout
from app.api.admin import global_search
from app.api.admin import employee_ledger
from app.api.admin import transactions as admin_transactions
from app.api import inventory as inventory_router
from app.api.admin import companies as admin_companies
from app.api.admin.applicants import router as admin_applicants_router
from app.api.public.public_applicant import router as public_applicant_router
from app.api.public.support import router as public_support_router
from app.api.public.applicant_onboarding import router as applicant_onboarding_router
from app.api.public.applicant_questions import router as applicant_questions_router
from app.api.admin.applicant_questions import router as admin_applicant_questions_router
from app.api.tripProfile import trip_maintenance as trip_maintenance_router
from app.api.tripProfile import trip_rate_rules
from app.api.tripProfile import trip_carry_rates
from app.api.office import trips as office_trip_review_router
from app.api import holidays as holiday_router
from app.api import minimum_wages as minimum_wages_router
from app.api.finance import closing_period as closing_period_router
from app.api import driver_utilization as driver_utilization_router
from app.api.finance import trips as finance_trips_router
from app.api.finance import expenses as finance_expense_router
from app.api.finance import expense_setup as finance_expense_setup_router
from app.api.finance import stock_issuance as stock_issuance_router
from app.api.finance import expense_summary as finance_expense_summary_router
from app.api import error_logs as error_logs_router
from app.api import file_links as file_links_router
from app.api import confidential as confidential_router
from app.api import system_logs as system_logs_router
from app.api import tickets as tickets_router
from app.api import mobile_crash as mobile_crash_router


logging.basicConfig(
    level=logging.INFO,
    format="%(levelname)s:%(name)s:%(message)s",
)

logger = logging.getLogger("main")


app = FastAPI(
    title=settings.APP_NAME,
    description="A simple HRIS API built with FastAPI",
    version="1.0.0",
)

# Naive UTC timestamps go out with a "Z", so the web and mobile apps show
# them in PH time (UTC+8) -- see app/core/utc_json.py.
from app.core.utc_json import UtcJsonMiddleware  # noqa: E402

app.add_middleware(UtcJsonMiddleware)


# Any HTTP error response (4xx/5xx) triggers a Slack alert to
# #production-errors -- every status code, not just a curated set. Set
# this to a specific set of codes instead of `None` if the channel ever
# gets too noisy and some codes need to be excluded.
ALERT_STATUS_CODES = None

# 401 is excluded by default -- the notification bells (HubAlertsBell,
# CashAdvanceAlertsBell) poll every 20s and, once a session's token
# expires, keep silently retrying with the stale token forever, so this
# was the single biggest source of noise in both Slack and the Error
# Logs table. It's "could not validate credentials", not a real bug to
# chase, so it isn't worth alerting on. Genuine bad-login-attempt 401s
# (POST /auth/login) still show up in the app's own auth logs.
EXCLUDED_ALERT_STATUS_CODES = {401}


def _should_alert(status_code: int) -> bool:
    if status_code in EXCLUDED_ALERT_STATUS_CODES:
        return False
    if ALERT_STATUS_CODES is None:
        return status_code >= 400
    return status_code in ALERT_STATUS_CODES


@app.exception_handler(HTTPException)
async def http_exception_handler(request: Request, exc: HTTPException):
    """Replicates FastAPI's default HTTPException handling exactly
    (same response shape/headers for every status code), but also posts
    a Slack alert for every error status."""
    if _should_alert(exc.status_code):
        user_id, username = get_request_user(request)
        send_response_alert(
            method=request.method,
            url=mask_path(str(request.url)),
            status_code=exc.status_code,
            detail=exc.detail,
            user_id=user_id,
            username=username,
        )
        log_error(
            method=request.method,
            url=mask_path(str(request.url)),
            status_code=exc.status_code,
            detail=exc.detail,
            user_id=user_id,
            username=username,
        )

    return JSONResponse(
        status_code=exc.status_code,
        content={"detail": exc.detail},
        headers=getattr(exc, "headers", None),
    )


@app.exception_handler(RequestValidationError)
async def validation_exception_handler(
    request: Request, exc: RequestValidationError
):
    """FastAPI/Pydantic request validation failures -- always a 422.
    Replicates the default response shape, plus a Slack alert."""
    errors = jsonable_encoder(exc.errors())

    if _should_alert(422):
        # The errors echo what was sent; keep bank / ID / pay / personal
        # values out of the error log and Slack (the response is unchanged).
        logged = redact_validation_errors(errors)
        user_id, username = get_request_user(request)
        send_response_alert(
            method=request.method,
            url=mask_path(str(request.url)),
            status_code=422,
            detail=logged,
            user_id=user_id,
            username=username,
        )
        log_error(
            method=request.method,
            url=mask_path(str(request.url)),
            status_code=422,
            detail=logged,
            user_id=user_id,
            username=username,
        )

    return JSONResponse(status_code=422, content={"detail": errors})


@app.exception_handler(Exception)
async def global_exception_handler(request: Request, exc: Exception):
    logger.error("UNHANDLED SERVER ERROR")
    logger.error("URL: %s %s", request.method, mask_path(str(request.url)))
    traceback.print_exc()

    # Best-effort Slack alert to #production-errors -- send_error_alert
    # never raises, so a broken/misconfigured webhook can never turn
    # into a second failure on top of the original error being handled.
    user_id, username = get_request_user(request)
    send_error_alert(
        method=request.method,
        url=mask_path(str(request.url)),
        exc=exc,
        traceback_text=traceback.format_exc(),
        user_id=user_id,
        username=username,
    )
    log_error(
        method=request.method,
        url=mask_path(str(request.url)),
        status_code=500,
        detail=str(exc),
        error_type=type(exc).__name__,
        traceback_text=traceback.format_exc(),
        user_id=user_id,
        username=username,
    )

    return JSONResponse(
        status_code=500,
        content={"detail": str(exc)},
    )


@app.on_event("startup")
def apply_scheduled_job_changes():
    # Work History changes scheduled for a date that has come.
    from app.core.database import SessionLocal
    from app.services.job_history import apply_due_changes

    db = SessionLocal()
    try:
        apply_due_changes(db)
    except Exception as exc:  # never block startup
        logger.warning("Scheduled job changes not applied: %s", exc)
    finally:
        db.close()


@app.on_event("startup")
def start_log_cleanup():
    # Once a day: Error Logs keep this month and last month; System Logs
    # keep 180 days. See app/services/log_cleanup.py.
    from app.services.log_cleanup import start_log_cleanup as start

    try:
        start()
    except Exception as exc:  # never block startup
        logger.warning("Log cleanup not started: %s", exc)


@app.on_event("startup")
def start_incentive_reports():
    # Incentive Reports: made at 4 AM (PH) on each program's release date;
    # checked every 30 min so a missed 4 AM is retried.
    from app.services.incentive_reports import start_background_job

    try:
        start_background_job()
    except Exception as exc:  # never block startup
        logger.warning("Incentive reports job not started: %s", exc)


@app.on_event("startup")
def start_missed_time_in_checks():
    # Scheduled employees not timed in -> their head is asked (and
    # emailed); see app/services/attendance_alerts.py. Every 5 minutes.
    from app.services.attendance_alerts import start_background_checks

    try:
        start_background_checks()
    except Exception as exc:  # never block startup
        logger.warning("Missed time in checks not started: %s", exc)


@app.middleware("http")
async def log_requests(request: Request, call_next):
    logger.info("REQUEST: %s %s", request.method, request.url)
    response = await call_next(request)
    logger.info("STATUS: %s", response.status_code)
    return response


# Uploaded files: every /uploads link in a JSON response goes out signed,
# valid for about an hour (app/core/signed_files.py).
@app.middleware("http")
async def sign_file_links(request: Request, call_next):
    response = await call_next(request)
    if "application/json" not in response.headers.get("content-type", ""):
        return response
    body = b"".join([chunk async for chunk in response.body_iterator])
    signed = sign_json_links(body)
    out = Response(content=signed, status_code=response.status_code, background=response.background)
    # Same headers (cookies included), new length.
    out.raw_headers = [
        (k, v) for k, v in response.raw_headers if k.lower() != b"content-length"
    ] + [(b"content-length", str(len(signed)).encode())]
    return out


# System Logs (superadmin): every change request -- who, URL, what was
# sent, the result and the rows it changed. See activity_log_service.py.
@app.middleware("http")
async def record_activity(request: Request, call_next):
    import time as _time

    from starlette.concurrency import run_in_threadpool

    from app.services import activity_log_service as activity

    path = request.url.path
    if not activity.should_log(request.method, path):
        return await call_next(request)

    content_type = request.headers.get("content-type", "")
    body_bytes = b""
    if "json" in content_type:
        try:
            if int(request.headers.get("content-length") or 0) <= 65536:
                body_bytes = await request.body()
        except Exception:
            body_bytes = b""

    token, changes = activity.start_capture()
    started = _time.perf_counter()
    status_code = 500
    try:
        response = await call_next(request)
        status_code = response.status_code
        return response
    finally:
        activity.stop_capture(token)
        forwarded = request.headers.get("x-forwarded-for", "")
        client_ip = forwarded.split(",")[0].strip() if forwarded else (
            request.client.host if request.client else None
        )
        await run_in_threadpool(
            activity.finish,
            changes,
            method=request.method,
            path=path,
            query=request.url.query,
            status_code=status_code,
            duration_ms=int((_time.perf_counter() - started) * 1000),
            headers=request.headers,
            client_ip=client_ip,
            body_bytes=body_bytes,
            content_type=content_type,
        )


allowed_origins = [
    "http://localhost:3000",
    "http://localhost:5173",
    "http://127.0.0.1:3000",
    "http://127.0.0.1:5173",
    "http://18.142.183.226",
    "https://portal.tytanprime.net",
    "http://portal.tytanprime.net",
    "http://192.168.1.141",

    # Vercel
    "https://tpc-hris-frontend.vercel.app",
    "https://tpcportal.tytanprime.net",
]   

app.add_middleware(
    CORSMiddleware,
    allow_origins=allowed_origins,
    allow_origin_regex=(
        r"^https?://("
        r"localhost|"
        r"127\.0\.0\.1|"
        r"192\.168\.\d+\.\d+|"
        r"10\.\d+\.\d+\.\d+|"
        r"172\.(1[6-9]|2\d|3[0-1])\.\d+\.\d+"
        r")(:\d+)?$"
        r"|^https://.*\.vercel\.app$"
    ),
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


app.include_router(map.router, prefix="/api")
app.include_router(health.router, prefix="/api")
app.include_router(auth.router, prefix="/api")
app.include_router(employees.router, prefix="/api")
app.include_router(attendance.router, prefix="/api")
app.include_router(dashboard.router, prefix="/api")
app.include_router(reminder.router, prefix="/api")
app.include_router(users.router, prefix="/api")
app.include_router(leave.router, prefix="/api")
app.include_router(overtime_request.router, prefix="/api")
app.include_router(department_head.router, prefix="/api")
app.include_router(employee_module_access.router, prefix="/api")
app.include_router(mobile_page_access.router, prefix="/api")
app.include_router(cash_advance_request.router, prefix="/api")
app.include_router(fuel_requests.router, prefix="/api")
app.include_router(org_chart.router, prefix="/api")
app.include_router(banks.router, prefix="/api")
app.include_router(preferences.router, prefix="/api")
app.include_router(cash_advance_settings.router, prefix="/api")
app.include_router(mobile_app_version.router, prefix="/api")
app.include_router(overtime_approval.router, prefix="/api")
app.include_router(payroll_deductions.router, prefix="/api")
app.include_router(payroll_cutoffs.router, prefix="/api")
app.include_router(payroll_groups.router, prefix="/api")
app.include_router(trip_expenses.router, prefix="/api")
app.include_router(admin_lane_budgets.router, prefix="/api")
app.include_router(schedule_changes.router, prefix="/api")
app.include_router(hr_dashboard.router, prefix="/api")
app.include_router(incentive_programs.router, prefix="/api")
app.include_router(incentive_runs.router, prefix="/api")
app.include_router(incentive_reports_api.router, prefix="/api")
app.include_router(gov_contributions.router, prefix="/api")
app.include_router(loan_amortization.router, prefix="/api")
app.include_router(payroll_runs.router, prefix="/api")
app.include_router(payroll_adjustments.router, prefix="/api")
app.include_router(hr_approvals_api.router, prefix="/api")
# Superadmin-only read-only payroll overview across all payroll groups.
app.include_router(payroll_view.router, prefix="/api")
# Superadmin-only: shipments blocked from pay runs and incentives.
app.include_router(blocked_shipments_api.router, prefix="/api")
app.include_router(schedule_template_router.router, prefix="/api")
app.include_router(attendance_locations_router.router, prefix="/api")
app.include_router(attendance_requests_router.router, prefix="/api")
app.include_router(photo_verify_router.router, prefix="/api")
app.include_router(trips.router, prefix="/api")
app.include_router(trip_maintenance_router.router, prefix="/api")
app.include_router(trip_rate_rules.router, prefix="/api")
app.include_router(trip_carry_rates.router, prefix="/api")

app.include_router(admin_trips.router, prefix="/api")
app.include_router(admin_trip_bypass.router, prefix="/api")
app.include_router(admin_trip_manual_entries.router, prefix="/api")
app.include_router(admin_trip_charges.router, prefix="/api")
app.include_router(admin_driver_monitoring.router, prefix="/api")
app.include_router(admin_route_rides.router, prefix="/api")
app.include_router(admin_cancelled_trips.router, prefix="/api")
app.include_router(admin_delivery_summary.router, prefix="/api")
app.include_router(stores.router, prefix="/api")
app.include_router(admin_customer_chart.router, prefix="/api")
app.include_router(admin_trip_corrections.router, prefix="/api")
app.include_router(admin_trip_category.router, prefix="/api")
app.include_router(admin_trip_date.router, prefix="/api")
app.include_router(cash_advance_corrections.router, prefix="/api")
app.include_router(origins.router, prefix="/api")
app.include_router(truck_types.router, prefix="/api")
app.include_router(admin_dispatch.router, prefix="/api")
app.include_router(admin_settings.router, prefix="/api")
app.include_router(page_titles.router, prefix="/api")
app.include_router(navigation_layout.router, prefix="/api")
app.include_router(global_search.router, prefix="/api")
app.include_router(employee_ledger.router, prefix="/api")
app.include_router(admin_transactions.router, prefix="/api")
app.include_router(inventory_router.router, prefix="/api")
app.include_router(admin_companies.router, prefix="/api")
app.include_router(admin_applicants_router)
app.include_router(admin_applicant_questions_router)

app.include_router(public_applicant_router)
app.include_router(public_support_router)
app.include_router(applicant_onboarding_router)
app.include_router(applicant_questions_router)

# finance
app.include_router(finance_trips_router.router, prefix="/api")  # Add this line to include the finance trips router
app.include_router(finance_expense_router.router, prefix="/api")  # Add this line to include the finance expense router
# Finance -> Expense Categories / Cost Centers
app.include_router(finance_expense_setup_router.router, prefix="/api")
app.include_router(finance_expense_summary_router.router, prefix="/api")
# Fleet Management -> Stock Issuance
app.include_router(stock_issuance_router.router, prefix="/api")

# office
app.include_router(office_trip_review_router.router, prefix="/api")  # Add this line to include the office trip review router

app.include_router(holiday_router.router, prefix="/api")  # Add this line to include the holiday router

app.include_router(error_logs_router.router, prefix="/api")
app.include_router(file_links_router.router, prefix="/api")
app.include_router(confidential_router.router, prefix="/api")
app.include_router(system_logs_router.router, prefix="/api")
app.include_router(tickets_router.router, prefix="/api")
app.include_router(minimum_wages_router.router, prefix="/api")
app.include_router(closing_period_router.router, prefix="/api")
app.include_router(driver_utilization_router.router, prefix="/api")
app.include_router(mobile_crash_router.router, prefix="/api")

# debugger
app.include_router(debugger.router, prefix="/api")


if settings.FILE_STORAGE == "local":
    os.makedirs(settings.UPLOAD_FOLDER, exist_ok=True)

    # Only signed, unexpired links are served (see app/core/signed_files.py);
    # attendance kiosk selfies stay public for now.
    app.mount(
        "/uploads",
        SignedStaticFiles(directory=settings.UPLOAD_FOLDER),
        name="uploads",
    )
