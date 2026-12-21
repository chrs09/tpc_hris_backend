"""Shared result cache for heavy read endpoints (HRIS: employee list, HR
Dashboard).

A cached result is computed once and handed to every user until either:
- a commit changes one of the tables its namespace depends on (detected on
  every SQLAlchemy session: web requests, the mobile app, background jobs),
- or its TTL runs out (safety net for raw SQL / changes made outside the app).

The server can run several processes (Azure), each with its own memory, so a
change is also published as a version number in `tpc_cache_versions`. Each
process re-reads that number at most every VERSION_CHECK_SECONDS, so another
process's save shows within about that long. If the table is missing (the
migration hasn't run) or the database can't be read, caching is simply off.

Results are deep-copied in and out, so callers may change what they get.
Per-user filtering (e.g. hiding pay) must happen after the cached part.
"""

from __future__ import annotations

import copy
import logging
import threading
import time
from typing import Any, Callable

from sqlalchemy import event, text
from sqlalchemy.orm import Session

logger = logging.getLogger(__name__)

DEFAULT_TTL = 300  # seconds
VERSION_CHECK_SECONDS = 2
MAX_ENTRIES_PER_NAMESPACE = 50


def _is_employee_file(obj) -> bool:
    return getattr(obj, "entity_type", None) == "employee"


# namespace -> tables it reads. A table may have a filter deciding which
# changed rows matter (tpc_files also holds trip photos etc.).
NAMESPACES: dict[str, dict[str, Callable[[Any], bool] | None]] = {
    "employees": {
        "tpc_employees": None,
        "tpc_users": None,
        "tpc_files": _is_employee_file,
        "tpc_employee_government_details": None,
        "tpc_schedule_templates": None,
        "tpc_employee_bank": None,
    },
    "hr_dashboard": {
        "tpc_employees": None,
        "tpc_files": _is_employee_file,
        "tpc_employee_government_details": None,
        "tpc_employee_document_expiries": None,
        "tpc_attendance_locations": None,
    },
}

_lock = threading.Lock()
_local_version: dict[str, int] = {ns: 0 for ns in NAMESPACES}
_shared_seen: dict[str, tuple[int | None, float]] = {}  # ns -> (version, read at)
_warned = False
_store: dict[str, dict[Any, tuple[int, int, float, Any]]] = {ns: {} for ns in NAMESPACES}


# ---------------------------------------------------------------------------
# Shared version (across server processes)
# ---------------------------------------------------------------------------
def _engine():
    from app.core.database import engine

    return engine


def _shared_version(ns: str) -> int | None:
    """The namespace's version in the database (None = caching off)."""
    now = time.monotonic()
    seen = _shared_seen.get(ns)
    if seen and now - seen[1] < VERSION_CHECK_SECONDS:
        return seen[0]
    try:
        with _engine().connect() as conn:
            row = conn.execute(
                text("SELECT version FROM tpc_cache_versions WHERE name = :n"),
                {"n": ns},
            ).first()
        version = int(row[0]) if row else 0
    except Exception:  # table missing / DB hiccup: don't cache
        version = None
    _shared_seen[ns] = (version, now)
    return version


def _bump_shared(namespaces: set[str]) -> None:
    try:
        with _engine().begin() as conn:
            for ns in namespaces:
                res = conn.execute(
                    text("UPDATE tpc_cache_versions SET version = version + 1 WHERE name = :n"),
                    {"n": ns},
                )
                if not res.rowcount:
                    conn.execute(
                        text("INSERT INTO tpc_cache_versions (name, version) VALUES (:n, 1)"),
                        {"n": ns},
                    )
    except Exception as exc:
        # Logged once: until the migration runs, every save would repeat it
        # (caching is off then anyway).
        global _warned
        if not _warned:
            _warned = True
            logger.warning("cache: could not publish invalidation %s: %s", namespaces, exc)


def invalidate(*namespaces: str) -> None:
    """Drop cached results (all namespaces if none given), here and in the
    other server processes."""
    names = set(namespaces) or set(NAMESPACES)
    with _lock:
        for ns in names:
            _local_version[ns] = _local_version.get(ns, 0) + 1
            _store.get(ns, {}).clear()
            _shared_seen.pop(ns, None)
    _bump_shared(names)


# ---------------------------------------------------------------------------
# Read through
# ---------------------------------------------------------------------------
def cached(ns: str, key: Any, compute: Callable[[], Any], ttl: int = DEFAULT_TTL) -> Any:
    """Return compute()'s result for (ns, key), from cache when still valid."""
    shared = _shared_version(ns)
    if shared is None:
        return compute()
    local = _local_version[ns]
    now = time.monotonic()
    hit = _store[ns].get(key)
    if hit and hit[0] == local and hit[1] == shared and hit[2] > now:
        return copy.deepcopy(hit[3])

    # Versions are taken before computing: a change committed meanwhile
    # makes this result stale on the next read instead of being missed.
    value = compute()
    with _lock:
        bucket = _store[ns]
        if len(bucket) >= MAX_ENTRIES_PER_NAMESPACE:
            bucket.pop(next(iter(bucket)))
        bucket[key] = (local, shared, now + ttl, copy.deepcopy(value))
    return value


# ---------------------------------------------------------------------------
# Invalidation from session commits
# ---------------------------------------------------------------------------
def _affected(table: str, obj=None) -> set[str]:
    out = set()
    for ns, tables in NAMESPACES.items():
        if table in tables:
            check = tables[table]
            if obj is None or check is None or check(obj):
                out.add(ns)
    return out


def _note(session: Session, namespaces: set[str]) -> None:
    if namespaces:
        session.info.setdefault("_cache_dirty", set()).update(namespaces)


def _after_flush(session: Session, flush_context) -> None:
    touched = set()
    for obj in list(session.new) + list(session.dirty) + list(session.deleted):
        table = getattr(getattr(obj, "__table__", None), "name", None)
        if table:
            touched |= _affected(table, obj)
    _note(session, touched)


def _do_orm_execute(state) -> None:
    # Bulk query.update() / delete() / insert() bypass the flush.
    if state.is_update or state.is_delete or state.is_insert:
        table = getattr(getattr(state.statement, "table", None), "name", None)
        if table:
            _note(state.session, _affected(table))


def _after_commit(session: Session) -> None:
    namespaces = session.info.pop("_cache_dirty", None)
    if namespaces:
        invalidate(*namespaces)


def _after_rollback(session: Session) -> None:
    session.info.pop("_cache_dirty", None)


event.listen(Session, "after_flush", _after_flush)
event.listen(Session, "do_orm_execute", _do_orm_execute)
event.listen(Session, "after_commit", _after_commit)
event.listen(Session, "after_rollback", _after_rollback)
