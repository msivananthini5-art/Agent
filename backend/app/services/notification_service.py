"""One-shot email delivery for due license alert cycles."""

from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date, datetime
from email.message import EmailMessage
from email.utils import parseaddr
from html import escape
import json
import logging
import smtplib
import ssl
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from sqlalchemy import func, select, update
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session, sessionmaker

from app.agent.date_agent import calculate_alert_date
from app.agent.decision_agent import evaluate_license
from app.agent.monitor_agent import MonitoringError, get_license_records
from app.ai.ollama_client import AIServiceError
from app.config import settings
from app.database.db import SessionLocal
from app.database.models import (
    AgentEvent,
    AlertHistory,
    EmailAudit,
    Employee,
    License,
    normalize_license_name,
    utc_now,
)
from app.services.ai_content_service import (
    ManagerEmailCopy,
    generate_manager_email_copy,
)
from app.services.history_service import record_alert_status


logger = logging.getLogger(__name__)
_TRUE_VALUES = {"true", "1", "yes", "on"}
_TERMINAL_CYCLE_STATUSES = {"PENDING", "SENDING", "SENT", "FAILED"}


class NotificationServiceError(RuntimeError):
    """Raised when a due-email run cannot safely process its database work."""


class NotificationConfigurationError(ValueError):
    """Raised when enabled email delivery is missing valid configuration."""


class EmailDeliveryError(RuntimeError):
    """Raised when SMTP rejects or cannot accept an email."""

    def __init__(self, error_type: str, message: str) -> None:
        super().__init__(message)
        self.error_type = error_type


@dataclass(frozen=True)
class SMTPSettings:
    host: str
    port: int
    username: str = field(repr=False)
    password: str = field(repr=False)
    email_from: str
    project_manager_email: str


@dataclass(frozen=True)
class NotificationSummary:
    sent: int = 0
    failed: int = 0
    skipped: int = 0
    disabled: bool = False
    checked: int = 0
    due: int = 0
    upcoming: int = 0
    expired: int = 0
    skipped_reason: str | None = None


def email_enabled() -> bool:
    return settings.EMAIL_ENABLED in _TRUE_VALUES


def mask_email_address(value: str) -> str | None:
    if not value or "@" not in value:
        return None
    local, domain = value.rsplit("@", 1)
    if not local or not domain:
        return None
    return f"{local[:1]}***@{domain}"


def _application_timezone() -> ZoneInfo:
    try:
        return ZoneInfo(settings.APP_TIMEZONE)
    except (ZoneInfoNotFoundError, ValueError) as exc:
        raise NotificationConfigurationError(
            "APP_TIMEZONE is not a valid IANA timezone."
        ) from exc


def _today(today_provider: Callable[[], date] | None) -> date:
    if today_provider is None:
        return datetime.now(_application_timezone()).date()
    value = today_provider()
    if isinstance(value, datetime) or not isinstance(value, date):
        raise TypeError("today_provider must return a datetime.date value")
    return value


def _address(value: str, setting_name: str) -> str:
    if not value or "\r" in value or "\n" in value or parseaddr(value)[1] != value:
        raise NotificationConfigurationError(
            f"{setting_name} must be a single email address."
        )
    return value


def _smtp_settings() -> SMTPSettings:
    try:
        port = int(settings.SMTP_PORT)
    except (TypeError, ValueError):
        raise NotificationConfigurationError("SMTP_PORT must be a valid port.") from None
    if not 1 <= port <= 65535:
        raise NotificationConfigurationError("SMTP_PORT must be a valid port.")

    username = settings.SMTP_USERNAME
    password = settings.SMTP_PASSWORD
    host = settings.SMTP_HOST
    if not host or not username or not password:
        raise NotificationConfigurationError(
            "SMTP_HOST, SMTP_USERNAME, and SMTP_PASSWORD are required."
        )

    return SMTPSettings(
        host=host,
        port=port,
        username=username,
        password=password,
        email_from=_address(settings.EMAIL_FROM, "EMAIL_FROM"),
        project_manager_email=_address(
            settings.PROJECT_MANAGER_EMAIL,
            "PROJECT_MANAGER_EMAIL",
        ),
    )


def build_license_email(
    license_records: list[dict[str, object]],
    today: date,
    config: SMTPSettings,
    copy: ManagerEmailCopy | None = None,
) -> EmailMessage:
    rows = []
    plain_rows = []
    for record in license_records:
        start_date = record["start_date"]
        end_date = record["end_date"]
        if not isinstance(start_date, date) or not isinstance(end_date, date):
            raise TypeError("license dates must be datetime.date values")
        alert_date = calculate_alert_date(end_date)
        days_remaining = (end_date - today).days
        employee_id = str(record["employee_id"])
        employee_name = str(record["employee_name"])
        department = str(record.get("department") or "")
        license_name = str(record["license_name"])
        rows.append(
            "<tr>"
            f"<td>{escape(employee_id)}</td>"
            f"<td>{escape(employee_name)}</td>"
            f"<td>{escape(department)}</td>"
            f"<td>{escape(license_name)}</td>"
            f"<td>{start_date.isoformat()}</td>"
            f"<td>{end_date.isoformat()}</td>"
            f"<td>{alert_date.isoformat()}</td>"
            f"<td>{days_remaining}</td>"
            "</tr>"
        )
        plain_rows.append(
            f"{employee_id} | {employee_name} | {department} | {license_name} | "
            f"{start_date.isoformat()} | {end_date.isoformat()} | "
            f"{alert_date.isoformat()} | {days_remaining} days remaining"
        )

    table_headers = (
        "Employee ID",
        "Employee Name",
        "Department",
        "License Name",
        "License Start Date",
        "License End Date",
        "Alert Date",
        "Days Remaining",
    )
    message = EmailMessage()
    message["Subject"] = (
        copy.subject
        if copy
        else f"LicenseIQ - License Expiry Alert - {today.isoformat()}"
    )
    message["From"] = config.email_from
    message["To"] = config.project_manager_email
    message.set_content(
        f"Total licenses requiring renewal: {len(license_records)}\n"
        f"Alert date: {today.isoformat()}\n\n"
        + (
            f"{copy.introduction}\n\n"
            if copy
            else (
                f"{len(license_records)} license(s) require renewal review today "
                f"({today.isoformat()}).\n\n"
            )
        )
        + "\n".join(plain_rows)
    )
    headline = (
        escape(copy.introduction)
        if copy
        else f"License expiry alerts for {today.isoformat()}"
    )
    message.add_alternative(
        "<html><body>"
        f"<h2>{headline}</h2>"
        f"<p><strong>Total licenses requiring renewal: {len(license_records)}</strong></p>"
        "<table border=\"1\" cellpadding=\"6\" cellspacing=\"0\">"
        "<thead><tr>"
        + "".join(f"<th>{escape(header)}</th>" for header in table_headers)
        + "</tr></thead><tbody>"
        + "".join(rows)
        + "</tbody></table>"
        "</body></html>",
        subtype="html",
    )
    return message


def _email_audit_body(
    license_records: list[dict[str, object]],
    today: date,
    copy: ManagerEmailCopy | None,
) -> str:
    lines = [
        copy.introduction
        if copy
        else "AI email content generation failed; no email was sent.",
        "",
    ]
    for record in license_records:
        start_date = record["start_date"]
        end_date = record["end_date"]
        lines.append(
            " | ".join(
                (
                    str(record["employee_id"]),
                    str(record["employee_name"]),
                    str(record.get("department") or ""),
                    str(record["license_name"]),
                    start_date.isoformat(),
                    end_date.isoformat(),
                    calculate_alert_date(end_date).isoformat(),
                    f"{(end_date - today).days} days remaining",
                )
            )
        )
    return "\n".join(lines)


def _create_email_audit(
    *,
    recipient: str,
    subject: str,
    body: str,
    history_ids: list[int],
    status: str,
    model_generated: bool,
    error_message: str | None,
    session_factory: sessionmaker[Session],
) -> int:
    with session_factory() as session:
        with session.begin():
            audit = EmailAudit(
                recipient=recipient or "[unconfigured]",
                subject=subject,
                body=body,
                alert_history_ids_json=json.dumps(history_ids),
                status=status,
                error_message=error_message,
                model_generated=model_generated,
            )
            session.add(audit)
            session.flush()
            return audit.id


def _finish_email_audit(
    audit_id: int,
    status: str,
    session_factory: sessionmaker[Session],
    *,
    error_message: str | None = None,
) -> None:
    with session_factory() as session:
        with session.begin():
            audit = session.get(EmailAudit, audit_id)
            if audit is None:
                raise NotificationServiceError(
                    "The email audit record could not be finalized."
                )
            audit.status = status
            audit.error_message = error_message


def _record_agent_event(
    event_type: str,
    message: str,
    status: str,
    session_factory: sessionmaker[Session],
    *,
    agent_name: str = "email_agent",
) -> None:
    try:
        with session_factory() as session:
            with session.begin():
                session.add(
                    AgentEvent(
                        agent_name=agent_name,
                        event_type=event_type,
                        message=message,
                        status=status,
                    )
                )
    except SQLAlchemyError as exc:
        logger.error(
            "Could not persist %s agent event (%s).",
            agent_name,
            type(exc).__name__,
        )


def record_agent_event(
    event_type: str,
    message: str,
    status: str,
    *,
    agent_name: str,
    session_factory: sessionmaker[Session] = SessionLocal,
) -> None:
    _record_agent_event(
        event_type,
        message,
        status,
        session_factory,
        agent_name=agent_name,
    )


def _active_license_records(
    session_factory: sessionmaker[Session],
) -> list[dict[str, object]]:
    with session_factory() as session:
        return get_license_records(session)


def _license_record_counts(
    session_factory: sessionmaker[Session],
) -> tuple[int, int]:
    with session_factory() as session:
        total = session.scalar(select(func.count()).select_from(License)) or 0
        active = (
            session.scalar(
                select(func.count())
                .select_from(License)
                .where(License.active.is_(True))
            )
            or 0
        )
    return total, active


def _claim_due_cycles(
    candidates: list[dict[str, object]],
    today: date,
    session_factory: sessionmaker[Session],
) -> list[dict[str, object]]:
    claimed_cycles: list[dict[str, object]] = []
    with session_factory() as session:
        with session.begin():
            for candidate in candidates:
                license_record = session.get(License, candidate["id"])
                if (
                    license_record is None
                    or not license_record.active
                    or license_record.end_date != candidate["end_date"]
                    or calculate_alert_date(license_record.end_date) != today
                ):
                    continue

                current_record = {
                    "id": license_record.id,
                    "employee_id": license_record.employee_id,
                    "employee_name": license_record.employee_name,
                    "license_name": license_record.license_name,
                    "license_key": license_record.license_key,
                    "department": (
                        session.get(Employee, license_record.employee_id).department
                        if session.get(Employee, license_record.employee_id)
                        else candidate.get("department")
                    ),
                    "start_date": license_record.start_date,
                    "end_date": license_record.end_date,
                }
                history = record_alert_status(
                    session,
                    current_record,
                    today,
                    "DUE",
                )
                claimed = session.execute(
                    update(AlertHistory)
                    .where(
                        AlertHistory.id == history.id,
                        AlertHistory.sent_at.is_(None),
                        AlertHistory.status.not_in(_TERMINAL_CYCLE_STATUSES),
                    )
                    .values(status="PENDING", error_message=None)
                )
                if claimed.rowcount == 1:
                    claimed_cycles.append({**current_record, "history_id": history.id})
    return claimed_cycles


def _finish_cycles(
    history_ids: list[int],
    status: str,
    session_factory: sessionmaker[Session],
    *,
    error_message: str | None = None,
) -> None:
    if not history_ids:
        return
    with session_factory() as session:
        with session.begin():
            result = session.execute(
                update(AlertHistory)
                .where(
                    AlertHistory.id.in_(history_ids),
                    AlertHistory.status == "PENDING",
                )
                .values(
                    status=status,
                    sent_at=utc_now() if status == "SENT" else None,
                    error_message=error_message,
                )
            )
            if result.rowcount != len(history_ids):
                raise NotificationServiceError(
                    "One or more claimed alert cycles could not be finalized."
                )


def _deliver(
    license_records: list[dict[str, object]],
    today: date,
    config: SMTPSettings,
    copy: ManagerEmailCopy,
) -> None:
    message = build_license_email(license_records, today, config, copy)
    _send_message(
        message,
        config,
        license_ids=[int(record["id"]) for record in license_records],
        alert_date=today,
    )


def _safe_smtp_error(exc: Exception, config: SMTPSettings) -> str:
    message = str(exc).replace("\r", " ").replace("\n", " ").strip()
    sensitive_values = (
        config.password,
        config.username,
        config.email_from,
        config.project_manager_email,
    )
    for value in sensitive_values:
        if value:
            message = message.replace(value, "[redacted]")
    return message[:500] or type(exc).__name__


def _send_message(
    message: EmailMessage,
    config: SMTPSettings,
    *,
    license_ids: list[int] | None = None,
    alert_date: date | None = None,
    test_email: bool = False,
) -> None:
    recipient = mask_email_address(config.project_manager_email) or "[unconfigured]"
    context = (
        f"test email recipient={recipient}"
        if test_email
        else f"license_ids={license_ids} alert_date={alert_date} recipient={recipient}"
    )

    def send(server: smtplib.SMTP) -> None:
        server.login(config.username, config.password)
        refused = server.send_message(
            message,
            from_addr=config.email_from,
            to_addrs=[config.project_manager_email],
        )
        if refused:
            raise smtplib.SMTPRecipientsRefused(refused)

    try:
        if config.port == 465:
            with smtplib.SMTP_SSL(
                config.host,
                config.port,
                timeout=30,
                context=ssl.create_default_context(),
            ) as server:
                logger.info(
                    "SMTP SSL connection established (%s:%s) %s",
                    config.host,
                    config.port,
                    context,
                )
                send(server)
        else:
            with smtplib.SMTP(config.host, config.port, timeout=30) as server:
                server.ehlo()
                server.starttls(context=ssl.create_default_context())
                server.ehlo()
                logger.info(
                    "SMTP STARTTLS connection established (%s:%s) %s",
                    config.host,
                    config.port,
                    context,
                )
                send(server)
    except smtplib.SMTPAuthenticationError as exc:
        safe_error = _safe_smtp_error(exc, config)
        logger.error("SMTP authentication failed %s: %s", context, safe_error)
        raise EmailDeliveryError(type(exc).__name__, safe_error) from None
    except Exception as exc:
        safe_error = _safe_smtp_error(exc, config)
        logger.error("SMTP connection or delivery failed %s: %s", context, safe_error)
        raise EmailDeliveryError(type(exc).__name__, safe_error) from None
    logger.info("SMTP accepted email for delivery %s", context)


def _record_email_event(
    status: str,
    message: str,
    session_factory: sessionmaker[Session],
) -> None:
    event_type = "email_sent" if status == "SENT" else "email_failed"
    _record_agent_event(event_type, message, status, session_factory)


def send_test_email(
    *,
    session_factory: sessionmaker[Session] = SessionLocal,
) -> str:
    """Send a manually requested SMTP test without touching license history."""
    try:
        config = _smtp_settings()
    except NotificationConfigurationError as exc:
        message = f"Test email was not sent: {exc}"
        logger.error("%s", message)
        _record_email_event("FAILED", message, session_factory)
        raise NotificationConfigurationError(message) from None

    message = EmailMessage()
    message["Subject"] = "LicenseIQ SMTP connection test"
    message["From"] = config.email_from
    message["To"] = config.project_manager_email
    message.set_content(
        "This is a manually requested LicenseIQ SMTP test message. "
        "No license alert was generated."
    )
    try:
        _send_message(message, config, test_email=True)
    except EmailDeliveryError as exc:
        detail = f"SMTP test email failed ({exc.error_type}): {exc}"
        _record_email_event("FAILED", detail, session_factory)
        raise EmailDeliveryError(exc.error_type, detail) from None

    masked_recipient = mask_email_address(config.project_manager_email)
    result = f"SMTP server accepted the test email for {masked_recipient}."
    _record_email_event("SENT", result, session_factory)
    return result


def send_due_license_notifications(
    *,
    today_provider: Callable[[], date] | None = None,
    session_factory: sessionmaker[Session] = SessionLocal,
) -> NotificationSummary:
    """Send one consolidated email for eligible cycles whose alert date is today."""
    today = _today(today_provider)
    try:
        total_count, active_count = _license_record_counts(session_factory)
        logger.info(
            "License expiry check reading SQLite: %s total record(s), "
            "%s active record(s), alert date evaluated against %s.",
            total_count,
            active_count,
            today.isoformat(),
        )
        records = _active_license_records(session_factory)
    except (MonitoringError, SQLAlchemyError) as exc:
        _record_agent_event(
            "delivery_failed",
            "Due license records could not be loaded.",
            "error",
            session_factory,
        )
        raise NotificationServiceError(
            "Due license records could not be loaded."
        ) from exc

    decisions = [
        (record, evaluate_license(record, today))
        for record in records
    ]
    for record, decision in decisions:
        logger.info(
            "License expiry decision employee_id=%s license=%r end_date=%s "
            "alert_date=%s today=%s status=%s",
            record["employee_id"],
            record["license_name"],
            record["end_date"].isoformat(),
            decision["alert_date"].isoformat(),
            today.isoformat(),
            decision["status"],
        )
    due_records = [
        record for record, decision in decisions if decision["status"] == "DUE"
    ]
    upcoming = sum(decision["status"] == "UPCOMING" for _, decision in decisions)
    expired = sum(decision["status"] == "EXPIRED" for _, decision in decisions)
    metrics = {
        "checked": len(records),
        "due": len(due_records),
        "upcoming": upcoming,
        "expired": expired,
    }

    if not email_enabled():
        logger.info(
            "Automated email disabled by EMAIL_ENABLED; checked %s active "
            "license(s), found %s due today, and will not send email.",
            len(records),
            len(due_records),
        )
        _record_agent_event(
            "delivery_disabled",
            f"Automated email is disabled; checked {len(records)} active "
            f"license(s), {len(due_records)} due today. No messages were sent.",
            "email_disabled",
            session_factory,
        )
        return NotificationSummary(
            disabled=True,
            skipped=len(due_records),
            skipped_reason="Automated email is disabled by EMAIL_ENABLED.",
            **metrics,
        )

    if not due_records:
        _record_agent_event(
            "no_due_alerts",
            f"No active license alert cycles are due today; checked {len(records)}.",
            "success",
            session_factory,
        )
        return NotificationSummary(**metrics)

    try:
        claimed_cycles = _claim_due_cycles(due_records, today, session_factory)
    except SQLAlchemyError as exc:
        logger.error(
            "Could not claim due alert cycles for %s (%s).",
            today,
            type(exc).__name__,
        )
        raise NotificationServiceError(
            "Due alert cycles could not be claimed."
        ) from exc

    if not claimed_cycles:
        logger.info(
            "Skipping duplicate delivery for %s due cycle(s); all are "
            "already pending or terminal.",
            len(due_records),
        )
        _record_agent_event(
            "duplicate_alert_skipped",
            f"All {len(due_records)} due alert cycles for {today} "
            "were already pending or terminal.",
            "skipped",
            session_factory,
        )
        return NotificationSummary(
            skipped=len(due_records),
            skipped_reason=(
                "All due alert cycles are already pending or terminal; "
                "duplicate delivery was prevented."
            ),
            **metrics,
        )

    history_ids = [int(record["history_id"]) for record in claimed_cycles]
    license_ids = [int(record["id"]) for record in claimed_cycles]
    masked_recipient = (
        mask_email_address(settings.PROJECT_MANAGER_EMAIL) or "[unconfigured]"
    )
    skipped = len(due_records) - len(claimed_cycles)

    email_facts = [
        {
            "employee_id": record["employee_id"],
            "employee_name": record["employee_name"],
            "department": record.get("department"),
            "license_name": record["license_name"],
            "start_date": record["start_date"].isoformat(),
            "end_date": record["end_date"].isoformat(),
            "alert_date": calculate_alert_date(record["end_date"]).isoformat(),
            "days_remaining": (record["end_date"] - today).days,
        }
        for record in claimed_cycles
    ]
    try:
        email_copy = generate_manager_email_copy(email_facts)
    except AIServiceError as exc:
        error_message = f"AI email generation failed ({type(exc).__name__})."
        audit_id = _create_email_audit(
            recipient=settings.PROJECT_MANAGER_EMAIL,
            subject=f"License expiry review - {today.isoformat()}",
            body=_email_audit_body(claimed_cycles, today, None),
            history_ids=history_ids,
            status="FAILED",
            model_generated=False,
            error_message=error_message,
            session_factory=session_factory,
        )
        _finish_cycles(
            history_ids,
            "FAILED",
            session_factory,
            error_message=error_message,
        )
        _record_email_event(
            "FAILED",
            f"{error_message} Audit ID {audit_id}; no email was sent.",
            session_factory,
        )
        summary = NotificationSummary(failed=1, skipped=skipped, **metrics)
    else:
        try:
            config = _smtp_settings()
            configuration_error = None
        except NotificationConfigurationError as exc:
            config = None
            configuration_error = str(exc)

        if config is None:
            failure_detail = (
                f"Email configuration is incomplete for alert_date={today} "
                f"license_ids={license_ids} recipient={masked_recipient}: "
                f"{configuration_error}"
            )
            audit_id = _create_email_audit(
                recipient=settings.PROJECT_MANAGER_EMAIL,
                subject=email_copy.subject,
                body=_email_audit_body(claimed_cycles, today, email_copy),
                history_ids=history_ids,
                status="FAILED",
                model_generated=True,
                error_message=configuration_error,
                session_factory=session_factory,
            )
            logger.error("%s audit_id=%s", failure_detail, audit_id)
            _finish_cycles(
                history_ids,
                "FAILED",
                session_factory,
                error_message=f"Email configuration failed: {configuration_error}",
            )
            _record_email_event("FAILED", failure_detail, session_factory)
            summary = NotificationSummary(
                failed=1,
                skipped=skipped,
                **metrics,
            )
        else:
            message = build_license_email(
                claimed_cycles,
                today,
                config,
                email_copy,
            )
            body = message.get_body(preferencelist=("plain",))
            audit_id = _create_email_audit(
                recipient=config.project_manager_email,
                subject=str(message["Subject"]),
                body=body.get_content() if body else "",
                history_ids=history_ids,
                status="PENDING",
                model_generated=True,
                error_message=None,
                session_factory=session_factory,
            )
            try:
                _deliver(claimed_cycles, today, config, email_copy)
            except EmailDeliveryError as exc:
                failure_detail = (
                    f"Email delivery failed for alert_date={today} "
                    f"license_ids={license_ids} ({exc.error_type}): {exc}"
                )
                logger.error("%s recipient=%s", failure_detail, masked_recipient)
                _finish_cycles(
                    history_ids,
                    "FAILED",
                    session_factory,
                    error_message=f"{exc.error_type}: {exc}",
                )
                _finish_email_audit(
                    audit_id,
                    "FAILED",
                    session_factory,
                    error_message=f"{exc.error_type}: {exc}",
                )
                _record_email_event("FAILED", failure_detail, session_factory)
                summary = NotificationSummary(
                    failed=1,
                    skipped=skipped,
                    **metrics,
                )
            else:
                _finish_cycles(history_ids, "SENT", session_factory)
                _finish_email_audit(audit_id, "SENT", session_factory)
                success_detail = (
                    f"Consolidated email sent for alert_date={today} "
                    f"license_ids={license_ids} recipient="
                    f"{mask_email_address(config.project_manager_email)}; "
                    f"audit_id={audit_id}"
                )
                _record_email_event("SENT", success_detail, session_factory)
                summary = NotificationSummary(
                    sent=1,
                    skipped=skipped,
                    **metrics,
                )

    status = "success" if summary.failed == 0 else "error"
    _record_agent_event(
        "delivery_completed",
        f"Email run completed: {summary.sent} sent, {summary.failed} failed, "
        f"{summary.skipped} skipped; checked {summary.checked}, "
        f"{summary.due} due, {summary.upcoming} upcoming, "
        f"{summary.expired} expired.",
        status,
        session_factory,
    )
    return summary
