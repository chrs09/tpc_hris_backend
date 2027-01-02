from datetime import datetime

from sqlalchemy import Column, Date, DateTime, ForeignKey, Integer, String, Text

from app.core.database import Base


class ClosingLog(Base):
    """Every month close and reopen (Finance -> Closing Period). The latest
    row's closed_through is the company's closing date: transactions dated
    on or before it can't be added, edited or deleted
    (app/services/closing_period.py)."""

    __tablename__ = "tpc_closing_logs"

    id = Column(Integer, primary_key=True)
    action = Column(String(10), nullable=False)  # close | reopen
    closed_before = Column(Date, nullable=True)  # closing date before this
    closed_through = Column(Date, nullable=False)  # always a month end
    note = Column(Text, nullable=True)  # reason (required to reopen)
    # What was still unfinished when it was closed, JSON [{key, label, count}]
    open_items = Column(Text, nullable=True)
    user_id = Column(Integer, ForeignKey("tpc_users.id"), nullable=True)
    created_at = Column(DateTime, nullable=False, default=datetime.utcnow)
