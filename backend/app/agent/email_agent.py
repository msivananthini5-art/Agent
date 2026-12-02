"""License-renewal email agent that dispatches one daily due-license digest."""

from collections.abc import Callable
from datetime import date

from sqlalchemy.orm import Session, sessionmaker

from app.database.db import SessionLocal
from app.services.notification_service import (
    NotificationSummary,
    send_due_license_notifications,
)


def run_email_agent(
    *,
    today_provider: Callable[[], date] | None = None,
    session_factory: sessionmaker[Session] = SessionLocal,
) -> NotificationSummary:
    """Send one PM-only digest for alert cycles whose alert date is today."""
    return send_due_license_notifications(
        today_provider=today_provider,
        session_factory=session_factory,
    )
