"""License decision agent."""

from datetime import date, datetime
from typing import Any, Literal, TypedDict

from app.agent.date_agent import calculate_alert_date, get_today


DecisionStatus = Literal["UPCOMING", "DUE", "MISSED", "EXPIRED"]


class LicenseDecision(TypedDict):
    status: DecisionStatus
    alert_date: date
    explanation: str


def evaluate_license(
    record: dict[str, Any],
    today: date | None = None,
) -> LicenseDecision:
    """Make a deterministic expiry decision for one license."""
    evaluation_date = get_today() if today is None else today
    if isinstance(evaluation_date, datetime) or not isinstance(evaluation_date, date):
        raise TypeError("today must be a datetime.date value")

    end_date = record["end_date"]
    if isinstance(end_date, datetime) or not isinstance(end_date, date):
        raise TypeError("end_date must be a datetime.date value")

    alert_date = calculate_alert_date(end_date)
    if end_date < evaluation_date:
        status = "EXPIRED"
        explanation = (
            f"The license expired on {end_date.isoformat()}, before "
            f"today ({evaluation_date.isoformat()})."
        )
    elif alert_date > evaluation_date:
        status = "UPCOMING"
        explanation = (
            f"The alert date {alert_date.isoformat()} is after "
            f"today ({evaluation_date.isoformat()})."
        )
    elif alert_date == evaluation_date:
        status = "DUE"
        explanation = f"The alert date is today ({evaluation_date.isoformat()})."
    else:
        status = "MISSED"
        explanation = (
            f"The alert date {alert_date.isoformat()} has passed, but the license "
            f"expires on {end_date.isoformat()}, which is today or later."
        )

    return {
        "status": status,
        "alert_date": alert_date,
        "explanation": explanation,
    }
