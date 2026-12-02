"""Prepare structured advisory results from deterministic license decisions."""

from datetime import date, datetime
from app.agent.reasoning_agent import analyse_license


_ALLOWED_STATUSES = {"UPCOMING", "DUE", "MISSED", "EXPIRED"}


class AnalysisAgentError(ValueError):
    """Raised when a deterministic decision cannot be prepared for analysis."""


def analyze_license_record(
    decision: dict[str, object],
) -> dict[str, object]:
    """Add advisory analysis without changing deterministic decision fields."""
    license_id = decision.get("license_id")
    employee_id = decision.get("employee_id")
    license_name = decision.get("license_name")
    end_date = decision.get("end_date")
    alert_date = decision.get("alert_date")
    status = decision.get("status")
    explanation = decision.get("explanation")

    if (
        isinstance(license_id, bool)
        or not isinstance(license_id, int)
        or not isinstance(employee_id, str)
        or not isinstance(license_name, str)
        or isinstance(end_date, datetime)
        or not isinstance(end_date, date)
        or isinstance(alert_date, datetime)
        or not isinstance(alert_date, date)
        or not isinstance(status, str)
        or status not in _ALLOWED_STATUSES
        or not isinstance(explanation, str)
    ):
        raise AnalysisAgentError("The deterministic license result is incomplete.")

    ai_analysis = analyse_license(
        {
            "license_name": license_name,
            "end_date": end_date.isoformat(),
            "alert_date": alert_date.isoformat(),
            "status": status,
            "status_explanation": explanation,
        }
    )
    return {
        **decision,
        "ai_analysis": ai_analysis,
        "analysis_status": "success",
        "analysis_error": None,
    }
