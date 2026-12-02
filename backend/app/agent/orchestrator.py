"""Coordinate deterministic license agents and optional advisory analysis."""

from collections.abc import Callable
from datetime import date, datetime
import logging

from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.agent.analysis_agent import analyze_license_record
from app.agent.date_agent import get_today
from app.agent.license_agent import process_license_record
from app.agent.monitor_agent import get_license_records
from app.ai.ollama_client import (
    AIConfigurationError,
    AIInvalidResponseError,
    AIServiceError,
    AIServiceUnavailableError,
    AITimeoutError,
)
from app.database.db import SessionLocal
from app.database.models import AgentEvent


logger = logging.getLogger(__name__)


class OrchestrationError(RuntimeError):
    """Raised when deterministic license processing cannot be completed."""


def _event(
    agent_name: str,
    event_type: str,
    message: str,
    status: str,
) -> AgentEvent:
    return AgentEvent(
        agent_name=agent_name,
        event_type=event_type,
        message=message,
        status=status,
    )


def _record_events(
    events: list[AgentEvent],
    session: Session | None,
) -> None:
    if not events:
        return
    try:
        if session is not None:
            with session.begin_nested():
                session.add_all(events)
                session.flush()
            return

        with SessionLocal() as event_session:
            with event_session.begin():
                event_session.add_all(events)
    except SQLAlchemyError as exc:
        logger.error(
            "Could not persist agent execution events (%s).",
            type(exc).__name__,
        )


def _ai_error_code(error: Exception) -> str:
    if isinstance(error, AITimeoutError):
        return "timeout"
    if isinstance(error, AIServiceUnavailableError):
        return "unavailable"
    if isinstance(error, AIInvalidResponseError):
        return "invalid_response"
    if isinstance(error, AIConfigurationError):
        return "configuration_error"
    return "analysis_error"


def _failed_decision(record: dict[str, object]) -> dict[str, object]:
    return {
        "license_id": record["id"],
        "employee_id": record["employee_id"],
        "license_name": record["license_name"],
        "end_date": record["end_date"],
        "alert_date": None,
        "status": None,
        "explanation": "Deterministic license processing failed.",
        "ai_analysis": None,
        "analysis_status": "skipped",
        "analysis_error": "deterministic_error",
    }


def _process_deterministic_records(
    session: Session,
    today: date,
) -> tuple[list[dict[str, object]], int]:
    records = get_license_records(session)
    results: list[dict[str, object]] = []
    failures = 0
    for record in records:
        try:
            with session.begin_nested():
                result = process_license_record(session, record, today)
        except Exception as exc:
            failures += 1
            logger.error(
                "Deterministic license agent failed for one record (%s).",
                type(exc).__name__,
            )
            results.append(_failed_decision(record))
        else:
            results.append(result)
    session.flush()
    return results, failures


def run_orchestrator(
    session: Session | None = None,
    today_provider: Callable[[], date] | None = None,
) -> list[dict[str, object]]:
    """Run deterministic monitoring first, then optional per-license AI analysis."""
    today = get_today() if today_provider is None else today_provider()
    if isinstance(today, datetime) or not isinstance(today, date):
        raise TypeError("today_provider must return a datetime.date value")

    try:
        if session is None:
            with SessionLocal() as owned_session:
                with owned_session.begin():
                    decisions, deterministic_failures = (
                        _process_deterministic_records(owned_session, today)
                    )
        else:
            with session.begin_nested():
                decisions, deterministic_failures = _process_deterministic_records(
                    session,
                    today,
                )
    except Exception as exc:
        _record_events(
            [
                _event(
                    "orchestrator",
                    "execution_failed",
                    "Deterministic license processing could not be completed.",
                    "error",
                )
            ],
            session,
        )
        logger.error(
            "Deterministic orchestrator stage failed (%s).",
            type(exc).__name__,
        )
        raise OrchestrationError(
            "Deterministic license processing could not be completed."
        ) from exc

    license_count = len(decisions)
    successful_decisions = license_count - deterministic_failures
    stage_status = "partial" if deterministic_failures else "success"
    events = [
        _event(
            "monitor_agent",
            "execution_succeeded",
            f"Loaded {license_count} active license records.",
            "success",
        ),
        _event(
            "date_agent",
            "execution_partial" if deterministic_failures else "execution_succeeded",
            f"Calculated alert dates for {successful_decisions} of "
            f"{license_count} license records.",
            stage_status,
        ),
        _event(
            "decision_agent",
            "execution_partial" if deterministic_failures else "execution_succeeded",
            f"Determined statuses for {successful_decisions} of "
            f"{license_count} license records.",
            stage_status,
        ),
    ]

    results: list[dict[str, object]] = []
    analysis_failures = 0
    reasoning_successes = 0
    for decision in decisions:
        if decision["status"] is None:
            results.append(decision)
            continue
        try:
            result = analyze_license_record(decision)
        except AIServiceError as exc:
            analysis_failures += 1
            results.append(
                {
                    **decision,
                    "ai_analysis": None,
                    "analysis_status": "failed",
                    "analysis_error": _ai_error_code(exc),
                }
            )
        except Exception as exc:
            analysis_failures += 1
            logger.error(
                "Analysis agent failed for one license (%s).",
                type(exc).__name__,
            )
            results.append(
                {
                    **decision,
                    "ai_analysis": None,
                    "analysis_status": "failed",
                    "analysis_error": "analysis_error",
                }
            )
        else:
            reasoning_successes += 1
            results.append(result)

    analysis_count = successful_decisions
    if analysis_count == 0:
        reasoning_status = "skipped"
        reasoning_event = "execution_skipped"
        reasoning_message = "No successfully processed active licenses required advisory analysis."
        analysis_status = "skipped"
        analysis_event = "execution_skipped"
        analysis_message = "No license analysis results were available."
        orchestration_status = "success"
    elif analysis_failures:
        reasoning_status = "partial"
        reasoning_event = "execution_partial"
        reasoning_message = (
            f"Advisory reasoning succeeded for {reasoning_successes} of "
            f"{analysis_count} license records."
        )
        analysis_status = "partial"
        analysis_event = "execution_partial"
        analysis_message = (
            f"Analysis completed with {analysis_failures} failed license analyses."
        )
        orchestration_status = "partial"
    else:
        reasoning_status = "success"
        reasoning_event = "execution_succeeded"
        reasoning_message = (
            f"Advisory reasoning completed for {analysis_count} license records."
        )
        analysis_status = "success"
        analysis_event = "execution_succeeded"
        analysis_message = f"Prepared {analysis_count} structured analysis results."
        orchestration_status = stage_status

    if deterministic_failures or analysis_failures:
        orchestration_status = "partial"
    events.extend(
        [
            _event("reasoning_agent", reasoning_event, reasoning_message, reasoning_status),
            _event("analysis_agent", analysis_event, analysis_message, analysis_status),
            _event(
                "orchestrator",
                "execution_completed",
                f"Orchestration completed with status {orchestration_status}.",
                orchestration_status,
            ),
        ]
    )
    _record_events(events, session)
    return results
