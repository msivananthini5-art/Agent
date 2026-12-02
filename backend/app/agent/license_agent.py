"""License data processing agent."""
from collections.abc import Callable
from datetime import date, datetime
import logging

from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.agent.date_agent import get_today
from app.agent.monitor_agent import get_license_records
from app.agent.decision_agent import evaluate_license
from app.database.db import SessionLocal
from app.services.history_service import record_alert_status


logger = logging.getLogger(__name__)


class LicenseAgentError(RuntimeError):
    """Raised when a license monitoring run cannot be persisted."""


def _evaluate_active_licenses(
    session: Session,
    today: date,
) -> list[dict[str, object]]:
    records = get_license_records(session)
    return [process_license_record(session, record, today) for record in records]


def process_license_record(
    session: Session,
    record: dict[str, object],
    today: date,
) -> dict[str, object]:
    """Apply deterministic date and decision rules and record the alert cycle."""
    decision = evaluate_license(record, today)
    record_alert_status(
        session,
        record,
        decision["alert_date"],
        decision["status"],
    )
    return {
        "license_id": record["id"],
        "employee_id": record["employee_id"],
        "license_name": record["license_name"],
        "end_date": record["end_date"],
        "alert_date": decision["alert_date"],
        "status": decision["status"],
        "explanation": decision["explanation"],
    }


def run_license_agent(
    session: Session | None = None,
    today_provider: Callable[[], date] | None = None,
) -> list[dict[str, object]]:
    """Monitor active licenses, decide statuses, and record alert-cycle history."""
    today = get_today() if today_provider is None else today_provider()
    if isinstance(today, datetime) or not isinstance(today, date):
        raise TypeError("today_provider must return a datetime.date value")

    if session is not None:
        try:
            results = _evaluate_active_licenses(session, today)
            session.flush()
            return results
        except SQLAlchemyError as exc:
            logger.error(
                "Could not persist license monitoring results (%s).",
                type(exc).__name__,
            )
            raise LicenseAgentError(
                "Unable to persist license monitoring results."
            ) from exc

    try:
        with SessionLocal() as owned_session:
            with owned_session.begin():
                return _evaluate_active_licenses(owned_session, today)
    except SQLAlchemyError as exc:
        logger.error(
            "Could not persist license monitoring results (%s).",
            type(exc).__name__,
        )
        raise LicenseAgentError(
            "Unable to persist license monitoring results."
        ) from exc