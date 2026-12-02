"""Driver self-dispatch: a driver fills in their own Trip Dispatch.

Allowed only before a daily cut-off time (Philippine time), e.g. 06:00:
before it the driver dispatches their own trip; from it on the
coordinators do. Superadmin -- or anyone ticked "Trip Dispatch -> Driver
self-dispatch time" on the Org Chart -- changes the time any day (e.g. the
coordinator isn't in yet at 06:01 -> move it to 08:00).

The driver only enters the shipment numbers (each with its store) and the
helpers. Their name, assigned unit and origin are filled in:
CPDC drivers -> Coca Cola Cebu Plant (the default), CDC -> Coca Cola
Consolacion DC."""

import json
from datetime import datetime, time, timedelta

from sqlalchemy.orm import Session

KEY = "driver_self_dispatch"
DEFAULT = {"enabled": True, "until": "06:00"}
SETTINGS_MODULE = "trip_management.self_dispatch_time"

ORIGIN_CPDC = "Coca Cola Cebu Plant"
ORIGIN_CDC = "Coca Cola Consolacion DC"


def now_ph() -> datetime:
    return datetime.utcnow() + timedelta(hours=8)


def settings(db: Session) -> dict:
    from app.models.app_setting import AppSetting

    row = db.query(AppSetting).filter(AppSetting.key == KEY).first()
    try:
        saved = json.loads(row.value) if row and row.value else {}
    except ValueError:
        saved = {}
    out = {**DEFAULT, **{k: v for k, v in saved.items() if k in DEFAULT}}
    out["updated_by"] = saved.get("updated_by")
    out["updated_at"] = saved.get("updated_at")
    return out


def parse_hhmm(value: str) -> time:
    hours, minutes = str(value).strip().split(":")[:2]
    return time(int(hours), int(minutes))


def save(db: Session, enabled: bool, until: str, by_name: str | None) -> dict:
    from app.models.app_setting import AppSetting

    parse_hhmm(until)  # raises ValueError when not HH:MM
    value = {
        "enabled": bool(enabled),
        "until": until,
        "updated_by": by_name,
        "updated_at": now_ph().strftime("%b %d, %Y %I:%M %p"),
    }
    row = db.query(AppSetting).filter(AppSetting.key == KEY).first()
    if row is None:
        row = AppSetting(
            key=KEY,
            value=json.dumps(value),
            description="Drivers can dispatch their own trip before this PH time each day.",
        )
        db.add(row)
    else:
        row.value = json.dumps(value)
    db.commit()
    return settings(db)


def window(db: Session) -> dict:
    """{open, until, enabled, message} for right now."""
    s = settings(db)
    until = parse_hhmm(s["until"])
    now = now_ph().time()
    is_open = bool(s["enabled"]) and now < until
    label = until.strftime("%I:%M %p").lstrip("0")
    if not s["enabled"]:
        message = "Driver self-dispatch is turned off. Ask your coordinator to dispatch your trip."
    elif is_open:
        message = f"You can dispatch your own trip until {label} today."
    else:
        message = f"Self-dispatch closed at {label}. Your coordinator dispatches trips from then on."
    return {**s, "open": is_open, "until_label": label, "message": message}


def can_edit_settings(db: Session, user) -> bool:
    from app.core.dependencies import has_editable_grant

    return has_editable_grant(db, user, [SETTINGS_MODULE])


def origin_for(db: Session, department: str | None):
    """CDC drivers start at Consolacion DC; everyone else at Cebu Plant."""
    from app.models.stores import Store

    dept = (department or "").lower()
    name = ORIGIN_CDC if dept.startswith("cdc") else ORIGIN_CPDC
    return db.query(Store).filter(Store.name.ilike(name)).first()
