"""Agent status and manual orchestration routes."""

from datetime import date, datetime
import json
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel
from sqlalchemy import func, or_, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session, sessionmaker

from app.agent.date_agent import get_today
from app.agent.decision_agent import evaluate_license
from app.agent.monitor_agent import MonitoringError, get_license_records
from app.agent.scheduler import get_next_run_time, is_scheduler_running
from app.agent.orchestrator import OrchestrationError, run_orchestrator
from app.config import settings
from app.database.db import engine, get_database_file_path, get_db
from app.database.models import AgentEvent, License
from app.security import require_api_token
from app.services.notification_service import (
    EmailDeliveryError,
    NotificationConfigurationError,
    _smtp_settings,
    mask_email_address,
    send_test_email,
)


AgentName = Literal[
    "monitor_agent",
    "date_agent",
    "decision_agent",
    "reasoning_agent",
    "analysis_agent",
    "email_agent",
    "scheduler",
    "orchestrator",
]
_AGENT_NAMES: tuple[AgentName, ...] = (
    "monitor_agent",
    "date_agent",
    "decision_agent",
    "reasoning_agent",
    "analysis_agent",
    "email_agent",
    "scheduler",
    "orchestrator",
)
_AI_ENABLED_VALUES = {"true", "1", "yes", "on"}


class AgentStatusItem(BaseModel):
    agent_name: AgentName
    enabled: bool
    last_status: str
    last_event_type: str | None
    last_event_at: datetime | None


class AgentStatusResponse(BaseModel):
    agents: list[AgentStatusItem]


class EmailStatusResponse(BaseModel):
    smtp_configured: bool
    email_enabled: bool
    project_manager_recipient: str | None
    last_email_attempt_at: datetime | None
    last_email_status: Literal["SENT", "FAILED"] | None
    smtp_error: str | None


class EmailTestResponse(BaseModel):
    status: Literal["SENT"]
    message: str


class SchedulerStatusResponse(BaseModel):
    scheduler_status: Literal["RUNNING", "STOPPED"]
    next_execution_at: datetime | None
    timezone: str
    schedule_time: str
    alert_days: int
    email_enabled: bool
    last_execution_at: datetime | None
    last_execution_result: str | None
    last_skipped_reason: str | None
    licenses_checked: int
    licenses_due_today: int
    emails_sent: int
    failed_emails: int
    upcoming_licenses: int
    expired_licenses: int


class LicenseDiagnosticItem(BaseModel):
    employee_id: str
    employee_name: str
    license_name: str
    end_date: date
    alert_date: date
    today: date
    status: str
    email_candidate: bool


class AgentDiagnosticResponse(BaseModel):
    database_file_path: str
    total_license_records: int
    active_license_records: int
    scheduler_running: bool
    timezone: str
    schedule_time: str
    alert_days: int
    email_enabled: bool
    project_manager_email_masked: str | None
    last_scheduler_execution_at: datetime | None
    last_execution_result: str | None
    last_skipped_reason: str | None
    due_today_licenses: int
    smtp_configured: bool


class AgentDiagnosticRunResponse(BaseModel):
    database_file_path: str
    total_license_records: int
    active_license_records: int
    today: date
    email_enabled: bool
    due_today_licenses: int
    email_would_be_sent: bool
    records: list[LicenseDiagnosticItem]


class AgentPreviewResponse(BaseModel):
    checked: int
    due_today: int
    upcoming: int
    missed: int
    expired: int


class AgentEventItem(BaseModel):
    id: int
    agent_name: str
    event_type: str
    message: str
    status: str
    created_at: datetime


class AgentEventPage(BaseModel):
    page: int
    page_size: int
    total: int
    items: list[AgentEventItem]


class AgentRunResult(BaseModel):
    license_id: int
    employee_id: str
    license_name: str
    end_date: date
    alert_date: date | None
    status: str | None
    explanation: str
    ai_analysis: dict[str, object] | None = None
    analysis_status: str
    analysis_error: str | None = None


class AgentRunResponse(BaseModel):
    status: Literal["success", "partial"]
    processed_count: int
    deterministic_failures: int
    analysis_failures: int
    results: list[AgentRunResult]


router = APIRouter(
    prefix="/api",
    tags=["agents"],
    dependencies=[Depends(require_api_token)],
)


def _is_ai_configured() -> bool:
    return (
        settings.AI_PROVIDER == "ollama"
        and settings.AI_ENABLED in _AI_ENABLED_VALUES
        and bool(settings.OLLAMA_BASE_URL)
        and bool(settings.OLLAMA_MODEL)
    )


@router.get("/agent/email-status", response_model=EmailStatusResponse)
def get_email_status(session: Session = Depends(get_db)) -> EmailStatusResponse:
    try:
        config = _smtp_settings()
    except NotificationConfigurationError:
        config = None

    try:
        latest_attempt = session.scalar(
            select(AgentEvent)
            .where(
                AgentEvent.agent_name == "email_agent",
                AgentEvent.event_type.in_(("email_sent", "email_failed")),
            )
            .order_by(AgentEvent.created_at.desc(), AgentEvent.id.desc())
            .limit(1)
        )
    except SQLAlchemyError:
        raise HTTPException(
            status_code=500,
            detail="Email status could not be loaded.",
        ) from None

    status = latest_attempt.status if latest_attempt is not None else None
    return EmailStatusResponse(
        smtp_configured=config is not None,
        email_enabled=settings.EMAIL_ENABLED in _AI_ENABLED_VALUES,
        project_manager_recipient=mask_email_address(
            settings.PROJECT_MANAGER_EMAIL
        ),
        last_email_attempt_at=(
            latest_attempt.created_at if latest_attempt is not None else None
        ),
        last_email_status=status if status in {"SENT", "FAILED"} else None,
        smtp_error=(
            latest_attempt.message
            if latest_attempt is not None and status == "FAILED"
            else None
        ),
    )


@router.post("/agent/test-email", response_model=EmailTestResponse)
def test_email(session: Session = Depends(get_db)) -> EmailTestResponse:
    session_factory = sessionmaker(
        bind=session.get_bind(),
        autoflush=False,
        expire_on_commit=False,
        class_=Session,
    )
    try:
        message = send_test_email(session_factory=session_factory)
    except NotificationConfigurationError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from None
    except EmailDeliveryError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from None
    return EmailTestResponse(status="SENT", message=message)


@router.get(
    "/agents/scheduler-status",
    response_model=SchedulerStatusResponse,
)
def get_scheduler_status(
    session: Session = Depends(get_db),
) -> SchedulerStatusResponse:
    event_types = (
        "daily_job_completed",
        "daily_job_failed",
        "startup_catch_up_completed",
        "startup_catch_up_failed",
    )
    try:
        last_event = session.scalar(
            select(AgentEvent)
            .where(
                AgentEvent.agent_name == "scheduler",
                AgentEvent.event_type.in_(event_types),
            )
            .order_by(AgentEvent.created_at.desc(), AgentEvent.id.desc())
            .limit(1)
        )
    except SQLAlchemyError:
        raise HTTPException(
            status_code=500,
            detail="Scheduler execution history could not be loaded.",
        ) from None

    payload: dict[str, object] = {}
    if last_event is not None:
        try:
            decoded = json.loads(last_event.message)
            if isinstance(decoded, dict):
                payload = decoded
        except (json.JSONDecodeError, TypeError):
            payload = {}

    last_execution_at = last_event.created_at if last_event is not None else None
    payload_started_at = payload.get("started_at")
    if isinstance(payload_started_at, str):
        try:
            last_execution_at = datetime.fromisoformat(payload_started_at)
        except ValueError:
            pass

    try:
        execution_result = (
            _execution_result(last_event, payload, session)
            if last_event is not None
            else None
        )
    except SQLAlchemyError:
        raise HTTPException(
            status_code=500,
            detail="Scheduler execution details could not be loaded.",
        ) from None

    return SchedulerStatusResponse(
        scheduler_status="RUNNING" if is_scheduler_running() else "STOPPED",
        next_execution_at=get_next_run_time(),
        timezone=settings.APP_TIMEZONE,
        schedule_time=(
            f"{settings.SCHEDULE_HOUR:02d}:{settings.SCHEDULE_MINUTE:02d}"
        ),
        alert_days=settings.ALERT_DAYS,
        email_enabled=settings.EMAIL_ENABLED in _AI_ENABLED_VALUES,
        last_execution_at=last_execution_at,
        last_execution_result=execution_result,
        last_skipped_reason=_last_skipped_reason(
            session,
            last_event,
            payload,
        ),
        licenses_checked=int(payload.get("checked", 0)),
        licenses_due_today=int(payload.get("due", 0)),
        emails_sent=int(payload.get("sent", 0)),
        failed_emails=int(payload.get("failed", 0)),
        upcoming_licenses=int(payload.get("upcoming", 0)),
        expired_licenses=int(payload.get("expired", 0)),
    )


def _event_payload(event: AgentEvent | None) -> dict[str, object]:
    if event is None:
        return {}
    try:
        decoded = json.loads(event.message)
    except (json.JSONDecodeError, TypeError):
        return {}
    return decoded if isinstance(decoded, dict) else {}


def _execution_result(
    event: AgentEvent,
    payload: dict[str, object],
    session: Session,
) -> str:
    status = str(payload.get("status", event.status))
    checked_count = payload.get("checked")
    if (
        status == "skipped"
        and isinstance(checked_count, int)
        and checked_count > 0
    ):
        email_enabled_in_run = payload.get("email_enabled")
        if email_enabled_in_run is False:
            return "email_disabled"
        if email_enabled_in_run is None:
            start_value = payload.get("started_at")
            finish_value = payload.get("finished_at")
            if isinstance(start_value, str) and isinstance(finish_value, str):
                try:
                    started_at = datetime.fromisoformat(start_value)
                    finished_at = datetime.fromisoformat(finish_value)
                except ValueError:
                    started_at = finished_at = None
                if started_at is not None and finished_at is not None:
                    disabled_event = session.scalar(
                        select(AgentEvent.id)
                        .where(
                            AgentEvent.agent_name == "email_agent",
                            AgentEvent.event_type == "delivery_disabled",
                            AgentEvent.created_at >= started_at,
                            AgentEvent.created_at <= finished_at,
                        )
                        .limit(1)
                    )
                    if disabled_event is not None:
                        return "email_disabled"
            if settings.EMAIL_ENABLED not in _AI_ENABLED_VALUES:
                return "email_disabled"
    return status


def _last_skipped_reason(
    session: Session,
    last_execution: AgentEvent | None,
    payload: dict[str, object],
) -> str | None:
    skipped_events = session.scalars(
        select(AgentEvent)
        .where(
            or_(
                (
                    AgentEvent.agent_name == "scheduler"
                )
                & AgentEvent.event_type.in_(
                    ("daily_job_skipped", "startup_catch_up_skipped")
                ),
                (
                    AgentEvent.agent_name == "email_agent"
                )
                & AgentEvent.event_type.in_(
                    ("delivery_disabled", "duplicate_alert_skipped")
                ),
            )
        )
        .order_by(AgentEvent.created_at.desc(), AgentEvent.id.desc())
        .limit(1)
    ).first()
    if skipped_events is not None:
        event_payload = _event_payload(skipped_events)
        reason = event_payload.get("skipped_reason")
        if isinstance(reason, str) and reason:
            return reason
        return skipped_events.message

    reason = payload.get("skipped_reason")
    if isinstance(reason, str) and reason:
        return reason
    if payload.get("status") == "email_disabled":
        return (
            "Automated email is disabled; licenses were checked "
            "but no email was sent."
        )
    if last_execution is not None and last_execution.status == "skipped":
        return last_execution.message
    return None


@router.get("/agent/diagnostics", response_model=AgentDiagnosticResponse)
def get_agent_diagnostics(
    session: Session = Depends(get_db),
) -> AgentDiagnosticResponse:
    try:
        total_records = session.scalar(select(func.count()).select_from(License)) or 0
        active_records = session.scalar(
            select(func.count())
            .select_from(License)
            .where(License.active.is_(True))
        ) or 0
        records = get_license_records(session)
        today = get_today()
        due_count = sum(
            evaluate_license(record, today)["status"] == "DUE"
            for record in records
        )
        execution_events = (
            "daily_job_completed",
            "daily_job_failed",
            "startup_catch_up_completed",
            "startup_catch_up_failed",
        )
        last_execution = session.scalar(
            select(AgentEvent)
            .where(
                AgentEvent.agent_name == "scheduler",
                AgentEvent.event_type.in_(execution_events),
            )
            .order_by(AgentEvent.created_at.desc(), AgentEvent.id.desc())
            .limit(1)
        )
    except (SQLAlchemyError, MonitoringError):
        raise HTTPException(
            status_code=503,
            detail="Agent diagnostics could not read the configured SQLite database.",
        ) from None

    payload = _event_payload(last_execution)
    timestamp = payload.get("started_at") or payload.get("finished_at")
    try:
        last_execution_at = (
            datetime.fromisoformat(timestamp)
            if isinstance(timestamp, str)
            else last_execution.created_at if last_execution is not None else None
        )
    except ValueError:
        last_execution_at = last_execution.created_at if last_execution else None

    try:
        execution_result = (
            _execution_result(last_execution, payload, session)
            if last_execution is not None
            else None
        )
    except SQLAlchemyError:
        raise HTTPException(
            status_code=503,
            detail="Scheduler execution details could not be loaded.",
        ) from None

    try:
        _smtp_settings()
        smtp_configured = True
    except NotificationConfigurationError:
        smtp_configured = False

    return AgentDiagnosticResponse(
        database_file_path=get_database_file_path(),
        total_license_records=total_records,
        active_license_records=active_records,
        scheduler_running=is_scheduler_running(),
        timezone=settings.APP_TIMEZONE,
        schedule_time=(
            f"{settings.SCHEDULE_HOUR:02d}:{settings.SCHEDULE_MINUTE:02d}:00"
        ),
        alert_days=settings.ALERT_DAYS,
        email_enabled=settings.EMAIL_ENABLED in _AI_ENABLED_VALUES,
        project_manager_email_masked=mask_email_address(
            settings.PROJECT_MANAGER_EMAIL
        ),
        last_scheduler_execution_at=last_execution_at,
        last_execution_result=execution_result,
        last_skipped_reason=_last_skipped_reason(
            session,
            last_execution,
            payload,
        ),
        due_today_licenses=due_count,
        smtp_configured=smtp_configured,
    )


@router.post(
    "/agent/diagnostics/run",
    response_model=AgentDiagnosticRunResponse,
)
def run_agent_diagnostic(
    session: Session = Depends(get_db),
) -> AgentDiagnosticRunResponse:
    try:
        total_records = session.scalar(select(func.count()).select_from(License)) or 0
        active_records = session.scalar(
            select(func.count())
            .select_from(License)
            .where(License.active.is_(True))
        ) or 0
        records = get_license_records(session)
        today = get_today()
        details = []
        for record in records:
            decision = evaluate_license(record, today)
            details.append(
                LicenseDiagnosticItem(
                    employee_id=str(record["employee_id"]),
                    employee_name=str(record["employee_name"]),
                    license_name=str(record["license_name"]),
                    end_date=record["end_date"],
                    alert_date=decision["alert_date"],
                    today=today,
                    status=decision["status"],
                    email_candidate=decision["status"] == "DUE",
                )
            )
    except (SQLAlchemyError, MonitoringError):
        raise HTTPException(
            status_code=503,
            detail="Diagnostic run could not read the configured SQLite database.",
        ) from None

    due_count = sum(item.email_candidate for item in details)
    email_is_enabled = settings.EMAIL_ENABLED in _AI_ENABLED_VALUES
    return AgentDiagnosticRunResponse(
        database_file_path=get_database_file_path(),
        total_license_records=total_records,
        active_license_records=active_records,
        today=today,
        email_enabled=email_is_enabled,
        due_today_licenses=due_count,
        email_would_be_sent=due_count > 0 and email_is_enabled,
        records=details,
    )


@router.post("/agents/preview", response_model=AgentPreviewResponse)
def preview_agent_run(
    session: Session = Depends(get_db),
) -> AgentPreviewResponse:
    try:
        records = get_license_records(session)
        today = get_today()
        decisions = [
            evaluate_license(record, today)
            for record in records
        ]
    except MonitoringError:
        raise HTTPException(
            status_code=500,
            detail="License records could not be checked.",
        ) from None

    return AgentPreviewResponse(
        checked=len(decisions),
        due_today=sum(item["status"] == "DUE" for item in decisions),
        upcoming=sum(item["status"] == "UPCOMING" for item in decisions),
        missed=sum(item["status"] == "MISSED" for item in decisions),
        expired=sum(item["status"] == "EXPIRED" for item in decisions),
    )


@router.get("/agent/status", response_model=AgentStatusResponse, include_in_schema=False)
@router.get("/agents/status", response_model=AgentStatusResponse)
def get_agent_status(session: Session = Depends(get_db)) -> AgentStatusResponse:
    latest_by_agent: dict[str, AgentEvent] = {}
    try:
        events = session.scalars(
            select(AgentEvent)
            .where(
                AgentEvent.id.in_(
                    select(func.max(AgentEvent.id))
                    .where(AgentEvent.agent_name.in_(_AGENT_NAMES))
                    .group_by(AgentEvent.agent_name)
                )
            )
            .order_by(AgentEvent.id.desc())
        ).all()
    except SQLAlchemyError:
        raise HTTPException(
            status_code=500,
            detail="Agent status could not be loaded.",
        ) from None

    for event in events:
        if event.agent_name in _AGENT_NAMES and event.agent_name not in latest_by_agent:
            latest_by_agent[event.agent_name] = event

    agents = []
    for agent_name in _AGENT_NAMES:
        event = latest_by_agent.get(agent_name)
        if agent_name in {"reasoning_agent", "analysis_agent"}:
            enabled = _is_ai_configured()
        elif agent_name == "email_agent":
            enabled = settings.EMAIL_ENABLED in _AI_ENABLED_VALUES
        elif agent_name == "scheduler":
            enabled = is_scheduler_running()
        else:
            enabled = True
        agents.append(
            AgentStatusItem(
                agent_name=agent_name,
                enabled=enabled,
                last_status=event.status if event is not None else "not_run",
                last_event_type=event.event_type if event is not None else None,
                last_event_at=event.created_at if event is not None else None,
            )
        )
    return AgentStatusResponse(agents=agents)


@router.get("/agent/events", response_model=AgentEventPage, include_in_schema=False)
@router.get("/agents/events", response_model=AgentEventPage)
def list_agent_events(
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=100),
    agent_name: str | None = Query(default=None, max_length=100),
    session: Session = Depends(get_db),
) -> AgentEventPage:
    filters = [] if agent_name is None else [AgentEvent.agent_name == agent_name]
    try:
        total = session.scalar(
            select(func.count()).select_from(AgentEvent).where(*filters)
        ) or 0
        events = session.scalars(
            select(AgentEvent)
            .where(*filters)
            .order_by(AgentEvent.created_at.desc(), AgentEvent.id.desc())
            .offset((page - 1) * page_size)
            .limit(page_size)
        ).all()
    except SQLAlchemyError:
        raise HTTPException(
            status_code=500,
            detail="Agent events could not be loaded.",
        ) from None

    return AgentEventPage(
        page=page,
        page_size=page_size,
        total=total,
        items=[
            AgentEventItem(
                id=event.id,
                agent_name=event.agent_name,
                event_type=event.event_type,
                message=event.message,
                status=event.status,
                created_at=event.created_at,
            )
            for event in events
        ],
    )


@router.post(
    "/agent/run",
    response_model=AgentRunResponse,
    include_in_schema=False,
)
@router.post(
    "/agents/run",
    response_model=AgentRunResponse,
)
def run_agents(session: Session = Depends(get_db)) -> AgentRunResponse:
    try:
        results = run_orchestrator(session=session)
        session.commit()
    except OrchestrationError:
        session.rollback()
        raise HTTPException(
            status_code=500,
            detail="The deterministic license agent run could not be completed.",
        ) from None
    except SQLAlchemyError:
        session.rollback()
        raise HTTPException(
            status_code=500,
            detail="Agent results could not be saved.",
        ) from None

    deterministic_failures = sum(result["status"] is None for result in results)
    analysis_failures = sum(
        result.get("analysis_status") == "failed" for result in results
    )
    run_status = (
        "partial" if deterministic_failures or analysis_failures else "success"
    )
    return AgentRunResponse(
        status=run_status,
        processed_count=len(results),
        deterministic_failures=deterministic_failures,
        analysis_failures=analysis_failures,
        results=results,
    )
