"""License date analysis agent."""

from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

from app.config import settings


ALERT_LEAD_DAYS = settings.ALERT_DAYS


def get_today() -> date:
    """Return today's calendar date in the configured application timezone."""
    return datetime.now(ZoneInfo(settings.APP_TIMEZONE)).date()


def calculate_alert_date(end_date: date) -> date:
    """Calculate the alert date exactly 30 calendar days before expiry."""
    if isinstance(end_date, datetime) or not isinstance(end_date, date):
        raise TypeError("end_date must be a datetime.date value")
    return end_date - timedelta(days=settings.ALERT_DAYS)
