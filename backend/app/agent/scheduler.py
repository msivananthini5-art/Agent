"""Single-process APScheduler lifecycle for daily license email alerts."""

from datetime import date, datetime, time, timedelta, timezone
import json
import logging
from threading import Lock, RLock
from zoneinfo import ZoneInfo

from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.cron import CronTrigger
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError

from app.agent.email_agent import run_email_agent
from app.config import settings
from app.database.db import SessionLocal
from app.database.models import AgentEvent
from app.services.notification_service import (
    NotificationSummary,
    record_agent_event,
)


logger = logging.getLogger(__name__)
DAILY_JOB_ID = "licenseiq-daily-email-alerts"
_SCHEDULED_START_EVENTS = ("daily_job_started", "startup_catch_up_started")
_scheduler: BackgroundScheduler | None = None
_scheduler_lock = RLock()
_execution_lock = Lock()


def build_scheduler() -> BackgroundScheduler:
    """Create the configured daily job with a stable id and application timezone."""
    timezone = ZoneInfo(settings.APP_TIMEZONE)
    scheduler = BackgroundScheduler(timezone=timezone)
    scheduler.add_job(
        _run_scheduled_job,
        trigger=CronTrigger(
            hour=settings.SCHEDULE_HOUR,
            minute=settings.SCHEDULE_MINUTE,
            second=0,
            timezone=timezone,
        ),
        id=DAILY_JOB_ID,
        replace_existing=True,
        coalesce=True,
        max_instances=1,
        misfire_grace_time=3600,
    )
    return scheduler


def _record_scheduler_event(event_type: str, message: str, status: str) -> None:
    record_agent_event(
        event_type,
        message,
        status,
        agent_name="scheduler",
    )


def _summary_status(summary: NotificationSummary) -> str:
    if summary.disabled:
        return "email_disabled"
    if summary.failed and summary.sent:
        return "partial"
    if summary.failed:
        return "error"
    return "success"


def _has_execution_today(today: date) -> bool:
    timezone_info = ZoneInfo(settings.APP_TIMEZONE)
    local_start = datetime.combine(today, time.min, tzinfo=timezone_info)
    local_end = local_start + timedelta(days=1)
    utc_start = local_start.astimezone(timezone.utc)
    utc_end = local_end.astimezone(timezone.utc)
    with SessionLocal() as session:
        return (
            session.scalar(
                select(AgentEvent.id)
                .where(
                    AgentEvent.agent_name == "scheduler",
                    AgentEvent.event_type.in_(_SCHEDULED_START_EVENTS),
                    AgentEvent.created_at >= utc_start,
                    AgentEvent.created_at < utc_end,
                )
                .limit(1)
            )
            is not None
        )


def _event_payload(
    *,
    started_at: datetime,
    finished_at: datetime,
    status: str,
    summary: NotificationSummary | None,
    error: str | None = None,
    skipped_reason: str | None = None,
) -> str:
    payload: dict[str, object] = {
        "started_at": started_at.isoformat(),
        "finished_at": finished_at.isoformat(),
        "status": status,
        "checked": summary.checked if summary else 0,
        "due": summary.due if summary else 0,
        "sent": summary.sent if summary else 0,
        "failed": summary.failed if summary else 0,
        "upcoming": summary.upcoming if summary else 0,
        "expired": summary.expired if summary else 0,
    }
    if summary is not None:
        payload["email_enabled"] = not summary.disabled
    if error:
        payload["error"] = error
    if summary is not None and summary.skipped_reason:
        payload["skipped_reason"] = summary.skipped_reason
    elif skipped_reason:
        payload["skipped_reason"] = skipped_reason
    return json.dumps(payload, separators=(",", ":"))


def _execute_daily_run(event_prefix: str) -> NotificationSummary | None:
    timezone_info = ZoneInfo(settings.APP_TIMEZONE)
    with _execution_lock:
        started_at = datetime.now(timezone_info)
        try:
            if _has_execution_today(started_at.date()):
                reason = (
                    "A scheduled or catch-up run already started on "
                    f"{started_at.date()}; duplicate execution was prevented."
                )
                logger.info("%s", reason)
                finished_at = datetime.now(timezone_info)
                _record_scheduler_event(
                    f"{event_prefix}_skipped",
                    _event_payload(
                        started_at=started_at,
                        finished_at=finished_at,
                        status="skipped",
                        summary=None,
                        skipped_reason=reason,
                    ),
                    "skipped",
                )
                return None
        except SQLAlchemyError as exc:
            reason = (
                "The daily execution guard could not read scheduler history "
                f"({type(exc).__name__}); execution was not started."
            )
            logger.error(
                "%s",
                reason,
            )
            finished_at = datetime.now(timezone_info)
            _record_scheduler_event(
                f"{event_prefix}_failed",
                _event_payload(
                    started_at=started_at,
                    finished_at=finished_at,
                    status="error",
                    summary=None,
                    error=type(exc).__name__,
                    skipped_reason=reason,
                ),
                "error",
            )
            return None

        _record_scheduler_event(
            f"{event_prefix}_started",
            json.dumps({"started_at": started_at.isoformat()}),
            "running",
        )
        logger.info(
            "License expiry agent execution started at %s.",
            started_at.isoformat(),
        )
        try:
            summary = run_email_agent()
        except Exception as exc:
            finished_at = datetime.now(timezone_info)
            logger.error(
                "License expiry agent execution failed at %s (%s): %s",
                finished_at.isoformat(),
                type(exc).__name__,
                exc,
            )
            _record_scheduler_event(
                f"{event_prefix}_failed",
                _event_payload(
                    started_at=started_at,
                    finished_at=finished_at,
                    status="error",
                    summary=None,
                    error=f"{type(exc).__name__}: {exc}",
                    skipped_reason=(
                        "The monitoring or notification workflow raised an error."
                    ),
                ),
                "error",
            )
            return None

        finished_at = datetime.now(timezone_info)
        status = _summary_status(summary)
        _record_scheduler_event(
            f"{event_prefix}_completed",
            _event_payload(
                started_at=started_at,
                finished_at=finished_at,
                status=status,
                summary=summary,
            ),
            status,
        )
        logger.info(
            "License expiry agent execution completed at %s: "
            "%s checked, %s due, %s email(s) sent, %s failed.",
            finished_at.isoformat(),
            summary.checked,
            summary.due,
            summary.sent,
            summary.failed,
        )
        return summary


def _run_scheduled_job() -> None:
    _execute_daily_run("daily_job")


def _run_startup_catch_up() -> None:
    timezone_info = ZoneInfo(settings.APP_TIMEZONE)
    now = datetime.now(timezone_info)
    scheduled_time = time(settings.SCHEDULE_HOUR, settings.SCHEDULE_MINUTE)
    if now.replace(tzinfo=None).time() < scheduled_time:
        logger.info(
            "Startup before %s; waiting for the scheduled run on %s.",
            scheduled_time.isoformat(timespec="minutes"),
            now.date(),
        )
        return
    _execute_daily_run("startup_catch_up")


def start_scheduler(*, catch_up: bool = True) -> BackgroundScheduler:
    """Start one scheduler and only catch up today's run after 09:00."""
    global _scheduler

    with _scheduler_lock:
        if _scheduler is not None and _scheduler.running:
            return _scheduler

        scheduler = build_scheduler()
        scheduler.start()
        _scheduler = scheduler

    logger.info(
        "Daily license email scheduler started; scheduled time is %02d:%02d %s.",
        settings.SCHEDULE_HOUR,
        settings.SCHEDULE_MINUTE,
        settings.APP_TIMEZONE,
    )
    _record_scheduler_event(
        "scheduler_started",
        "Daily license email scheduler started for "
        f"{settings.SCHEDULE_HOUR:02d}:{settings.SCHEDULE_MINUTE:02d} "
        f"{settings.APP_TIMEZONE}.",
        "success",
    )
    if catch_up:
        _run_startup_catch_up()
    return scheduler


def stop_scheduler() -> None:
    """Stop the scheduler cleanly; repeated calls are safe."""
    global _scheduler

    with _scheduler_lock:
        scheduler = _scheduler
        if scheduler is None or not scheduler.running:
            _scheduler = None
            return
        scheduler.shutdown(wait=True)
        _scheduler = None

    _record_scheduler_event(
        "scheduler_stopped",
        "Daily license email scheduler stopped.",
        "success",
    )
    logger.info("Daily license email scheduler stopped.")


def is_scheduler_running() -> bool:
    with _scheduler_lock:
        return _scheduler is not None and _scheduler.running


def get_next_run_time() -> datetime | None:
    with _scheduler_lock:
        if _scheduler is None or not _scheduler.running:
            return None
        job = _scheduler.get_job(DAILY_JOB_ID)
        return job.next_run_time if job is not None else None
