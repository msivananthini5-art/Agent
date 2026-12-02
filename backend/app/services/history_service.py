"""License history service."""

from datetime import date
from typing import Literal

from sqlalchemy import select
from sqlalchemy.orm import Session
from sqlalchemy.dialects.sqlite import insert as sqlite_insert

from app.database.models import AlertHistory, normalize_license_name


DecisionStatus = Literal["UPCOMING", "DUE", "MISSED", "EXPIRED"]


def record_alert_status(
    session: Session,
    license_record: dict[str, object],
    alert_date: date,
    status: DecisionStatus,
) -> AlertHistory:
    """Create or update one license/expiry alert cycle without duplicating it."""
    values = {
        "license_id": license_record["id"],
        "employee_id": license_record["employee_id"],
        "license_key": license_record["license_key"],
        "license_name_normalized": normalize_license_name(
            str(license_record["license_name"])
        ),
        "end_date": license_record["end_date"],
        "alert_date": alert_date,
        "status": status,
    }
    statement = (
        sqlite_insert(AlertHistory)
        .values(**values)
        .on_conflict_do_nothing(
            index_elements=[
                AlertHistory.employee_id,
                AlertHistory.license_name_normalized,
                AlertHistory.end_date,
            ]
        )
    )
    session.execute(statement)

    history = session.scalar(
        select(AlertHistory).where(
            AlertHistory.employee_id == license_record["employee_id"],
            AlertHistory.license_name_normalized
            == normalize_license_name(str(license_record["license_name"])),
            AlertHistory.end_date == license_record["end_date"],
        )
    )
    if history is None:
        raise RuntimeError("The alert cycle could not be created or loaded.")

    if history.sent_at is None and history.status not in {
        "PENDING",
        "SENDING",
        "SENT",
        "FAILED",
    }:
        history.employee_id = license_record["employee_id"]
        history.license_key = license_record["license_key"]
        history.license_name_normalized = normalize_license_name(
            str(license_record["license_name"])
        )
        history.alert_date = alert_date
        history.status = status

    session.flush()
    return history
