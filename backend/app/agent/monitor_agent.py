"""License monitoring agent."""

import logging

from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session
from sqlalchemy import select

from app.database.db import SessionLocal
from app.database.models import Employee, License


logger = logging.getLogger(__name__)


class MonitoringError(RuntimeError):
    """Raised when active licenses cannot be read from SQLite."""


def _read_active_licenses(session: Session) -> list[dict[str, object]]:
    licenses = session.execute(
        select(License, Employee.department)
        .outerjoin(Employee, Employee.employee_id == License.employee_id)
        .where(License.active.is_(True))
        .order_by(License.id)
    ).all()
    return [
        {
            "id": license_record.id,
            "employee_id": license_record.employee_id,
            "employee_name": license_record.employee_name,
            "department": department,
            "license_name": license_record.license_name,
            "license_key": license_record.license_key,
            "start_date": license_record.start_date,
            "end_date": license_record.end_date,
            "active": license_record.active,
        }
        for license_record, department in licenses
    ]


def get_license_records(
    session: Session | None = None,
) -> list[dict[str, object]]:
    """Return active license records from SQLite without reading Excel files."""
    try:
        if session is not None:
            return _read_active_licenses(session)
        with SessionLocal() as owned_session:
            return _read_active_licenses(owned_session)
    except SQLAlchemyError as exc:
        logger.error(
            "Could not read active licenses from SQLite (%s).",
            type(exc).__name__,
        )
        raise MonitoringError("Unable to read active licenses from SQLite.") from exc
