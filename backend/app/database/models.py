"""SQLAlchemy models for LicenseIQ persistence."""

import re
from datetime import date, datetime, timezone
from typing import Any

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    Date,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, validates
from sqlalchemy.types import TypeDecorator


def utc_now() -> datetime:
    """Return the current UTC time as a timezone-aware datetime."""
    return datetime.now(timezone.utc)


def normalize_license_key(value: str) -> str:
    """Normalize a license key for storage and uniqueness checks."""
    if not isinstance(value, str):
        raise TypeError("license_key must be a string")

    normalized = " ".join(value.split()).casefold()
    if not normalized:
        raise ValueError("license_key cannot be empty")
    return normalized


def normalize_license_name(value: str) -> str:
    """Normalize license names for alert-cycle uniqueness."""
    if not isinstance(value, str):
        raise TypeError("license_name must be a string")

    normalized = " ".join(value.split()).casefold()
    if not normalized:
        raise ValueError("license_name cannot be empty")
    return normalized


def _require_date(value: Any, field_name: str) -> date:
    if isinstance(value, datetime) or not isinstance(value, date):
        raise TypeError(f"{field_name} must be a datetime.date value")
    return value


class UTCDateTime(TypeDecorator[datetime]):
    """Store UTC timestamps consistently and restore timezone awareness."""

    impl = DateTime
    cache_ok = True

    def load_dialect_impl(self, dialect: Any) -> Any:
        return dialect.type_descriptor(DateTime(timezone=False))

    def process_bind_param(self, value: datetime | None, dialect: Any) -> datetime | None:
        if value is None:
            return None
        if value.tzinfo is None:
            value = value.replace(tzinfo=timezone.utc)
        return value.astimezone(timezone.utc).replace(tzinfo=None)

    def process_result_value(self, value: datetime | None, dialect: Any) -> datetime | None:
        if value is None:
            return None
        if value.tzinfo is None:
            return value.replace(tzinfo=timezone.utc)
        return value.astimezone(timezone.utc)


class NormalizedLicenseKey(TypeDecorator[str]):
    """Normalize license keys for ORM and bulk SQLAlchemy writes."""

    impl = String
    cache_ok = True

    def __init__(self, length: int = 255) -> None:
        super().__init__(length=length)

    def process_bind_param(self, value: str | None, dialect: Any) -> str | None:
        if value is None:
            return None
        return normalize_license_key(value)


class Base(DeclarativeBase):
    pass


class Employee(Base):
    __tablename__ = "employees"

    employee_id: Mapped[str] = mapped_column(String(128), primary_key=True)
    employee_name: Mapped[str] = mapped_column(String(255), nullable=False)
    department: Mapped[str | None] = mapped_column(String(255), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        UTCDateTime(), nullable=False, default=utc_now
    )
    updated_at: Mapped[datetime] = mapped_column(
        UTCDateTime(), nullable=False, default=utc_now, onupdate=utc_now
    )


class License(Base):
    __tablename__ = "licenses"
    __table_args__ = (
        UniqueConstraint(
            "employee_id",
            "license_key",
            name="uq_licenses_employee_normalized_license_key",
        ),
        Index("ix_licenses_employee_name", "employee_name"),
        Index("ix_licenses_license_name", "license_name"),
        Index("ix_licenses_end_date_active", "end_date", "active"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    employee_id: Mapped[str] = mapped_column(String(128), nullable=False, index=True)
    employee_name: Mapped[str] = mapped_column(String(255), nullable=False)
    license_name: Mapped[str] = mapped_column(String(255), nullable=False)
    license_key: Mapped[str] = mapped_column(NormalizedLicenseKey(255), nullable=False)
    start_date: Mapped[date] = mapped_column(Date, nullable=False)
    end_date: Mapped[date] = mapped_column(Date, nullable=False)
    extra_data_json: Mapped[str] = mapped_column(
        Text, nullable=False, default="{}", server_default=text("'{}'")
    )
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False, default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(
        UTCDateTime(), nullable=False, default=utc_now, onupdate=utc_now
    )
    active: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=True, server_default=text("1")
    )

    @validates("license_key")
    def _normalize_license_key(self, key: str, value: str) -> str:
        return normalize_license_key(value)

    @validates("start_date", "end_date")
    def _validate_date(self, key: str, value: Any) -> date:
        return _require_date(value, key)


class AlertHistory(Base):
    __tablename__ = "alert_history"
    __table_args__ = (
        UniqueConstraint(
            "employee_id",
            "license_name_normalized",
            "end_date",
            name="uq_alert_history_employee_license_expiry_cycle",
        ),
        Index("ix_alert_history_employee_id", "employee_id"),
        Index("ix_alert_history_alert_date", "alert_date"),
        Index("ix_alert_history_status", "status"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    license_id: Mapped[int] = mapped_column(
        ForeignKey("licenses.id", ondelete="RESTRICT"), nullable=False
    )
    employee_id: Mapped[str] = mapped_column(String(128), nullable=False)
    license_key: Mapped[str] = mapped_column(NormalizedLicenseKey(255), nullable=False)
    license_name_normalized: Mapped[str] = mapped_column(
        String(255), nullable=False, default=""
    )
    end_date: Mapped[date] = mapped_column(Date, nullable=False)
    alert_date: Mapped[date] = mapped_column(Date, nullable=False)
    status: Mapped[str] = mapped_column(String(32), nullable=False)
    sent_at: Mapped[datetime | None] = mapped_column(UTCDateTime(), nullable=True)
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False, default=utc_now)

    @validates("end_date", "alert_date")
    def _validate_date(self, key: str, value: Any) -> date:
        return _require_date(value, key)


class RenewalHistory(Base):
    __tablename__ = "renewal_history"
    __table_args__ = (
        Index("ix_renewal_history_employee_date", "employee_id", "renewal_date"),
        Index("ix_renewal_history_license", "license_id"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    license_id: Mapped[int] = mapped_column(
        ForeignKey("licenses.id", ondelete="RESTRICT"), nullable=False
    )
    employee_id: Mapped[str] = mapped_column(String(128), nullable=False)
    license_name: Mapped[str] = mapped_column(String(255), nullable=False)
    old_end_date: Mapped[date] = mapped_column(Date, nullable=False)
    new_end_date: Mapped[date] = mapped_column(Date, nullable=False)
    renewal_date: Mapped[date] = mapped_column(Date, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        UTCDateTime(), nullable=False, default=utc_now
    )
    source: Mapped[str] = mapped_column(String(64), nullable=False)


class EmployeeChangeHistory(Base):
    __tablename__ = "employee_change_history"
    __table_args__ = (
        Index(
            "ix_employee_change_history_employee_changed",
            "employee_id",
            "changed_at",
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    employee_id: Mapped[str] = mapped_column(
        ForeignKey("employees.employee_id", ondelete="RESTRICT"),
        nullable=False,
    )
    license_id: Mapped[int | None] = mapped_column(
        ForeignKey("licenses.id", ondelete="RESTRICT"),
        nullable=True,
    )
    entity_type: Mapped[str] = mapped_column(String(32), nullable=False)
    changes_json: Mapped[str] = mapped_column(Text, nullable=False)
    source: Mapped[str] = mapped_column(String(64), nullable=False)
    changed_at: Mapped[datetime] = mapped_column(
        UTCDateTime(), nullable=False, default=utc_now
    )


class ImportHistory(Base):
    __tablename__ = "import_history"
    __table_args__ = (Index("ix_import_history_created_at", "created_at"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    filename: Mapped[str] = mapped_column(String(255), nullable=False)
    status: Mapped[str] = mapped_column(String(32), nullable=False)
    summary_json: Mapped[str] = mapped_column(Text, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        UTCDateTime(), nullable=False, default=utc_now
    )


class AgentExecution(Base):
    __tablename__ = "agent_executions"
    __table_args__ = (Index("ix_agent_executions_started_at", "started_at"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_input: Mapped[str] = mapped_column(Text, nullable=False)
    model_name: Mapped[str] = mapped_column(String(128), nullable=False)
    model_called: Mapped[bool] = mapped_column(Boolean, nullable=False)
    model_call_status: Mapped[str] = mapped_column(
        String(32), nullable=False, server_default=text("'legacy'")
    )
    ai_response: Mapped[str] = mapped_column(Text, nullable=False)
    selected_tool: Mapped[str | None] = mapped_column(String(128), nullable=True)
    tool_input_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    tool_execution_result: Mapped[str | None] = mapped_column(Text, nullable=True)
    database_changes: Mapped[str] = mapped_column(Text, nullable=False, default="none")
    master_excel_changes: Mapped[str] = mapped_column(Text, nullable=False, default="none")
    email_result: Mapped[str] = mapped_column(Text, nullable=False, default="not_requested")
    verification_status: Mapped[str] = mapped_column(String(32), nullable=False)
    started_at: Mapped[datetime] = mapped_column(
        UTCDateTime(), nullable=False, default=utc_now
    )
    finished_at: Mapped[datetime | None] = mapped_column(UTCDateTime(), nullable=True)


class EmailAudit(Base):
    __tablename__ = "email_audit"
    __table_args__ = (Index("ix_email_audit_created_at", "created_at"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    recipient: Mapped[str] = mapped_column(String(255), nullable=False)
    subject: Mapped[str] = mapped_column(String(500), nullable=False)
    body: Mapped[str] = mapped_column(Text, nullable=False)
    alert_history_ids_json: Mapped[str] = mapped_column(Text, nullable=False)
    status: Mapped[str] = mapped_column(String(32), nullable=False)
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)
    model_generated: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    created_at: Mapped[datetime] = mapped_column(
        UTCDateTime(), nullable=False, default=utc_now
    )


class AgentEvent(Base):
    __tablename__ = "agent_events"
    __table_args__ = (
        Index("ix_agent_events_agent_created", "agent_name", "created_at"),
        Index("ix_agent_events_event_type", "event_type"),
        Index("ix_agent_events_status", "status"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    agent_name: Mapped[str] = mapped_column(String(100), nullable=False)
    event_type: Mapped[str] = mapped_column(String(100), nullable=False)
    message: Mapped[str] = mapped_column(Text, nullable=False)
    status: Mapped[str] = mapped_column(String(32), nullable=False)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False, default=utc_now)


class AIAnalysis(Base):
    __tablename__ = "ai_analysis"
    __table_args__ = (
        Index("ix_ai_analysis_license_created", "license_id", "created_at"),
        Index("ix_ai_analysis_model_name", "model_name"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    license_id: Mapped[int] = mapped_column(
        ForeignKey("licenses.id", ondelete="RESTRICT"), nullable=False
    )
    model_name: Mapped[str] = mapped_column(String(128), nullable=False)
    prompt_version: Mapped[str] = mapped_column(String(64), nullable=False)
    analysis_text: Mapped[str] = mapped_column(Text, nullable=False)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False, default=utc_now)


class AppSetting(Base):
    __tablename__ = "app_settings"
    __table_args__ = (
        UniqueConstraint("setting_key", name="uq_app_settings_setting_key"),
        CheckConstraint(
            "lower(setting_key) NOT LIKE '%password%' "
            "AND lower(setting_key) NOT LIKE '%passwd%' "
            "AND lower(setting_key) NOT LIKE '%passphrase%' "
            "AND NOT (lower(setting_key) LIKE '%smtp%' "
            "AND (lower(setting_key) LIKE '%pass%' OR lower(setting_key) LIKE '%auth%'))",
            name="ck_app_settings_no_smtp_passwords",
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    setting_key: Mapped[str] = mapped_column(String(128), nullable=False)
    setting_value: Mapped[str] = mapped_column(Text, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        UTCDateTime(), nullable=False, default=utc_now, onupdate=utc_now
    )

    @validates("setting_key")
    def _validate_setting_key(self, key: str, value: str) -> str:
        if not isinstance(value, str):
            raise TypeError("setting_key must be a string")
        normalized = re.sub(r"[^a-z0-9]+", "_", value.strip().casefold()).strip("_")
        if not normalized:
            raise ValueError("setting_key cannot be empty")
        if (
            "password" in normalized
            or "passwd" in normalized
            or "passphrase" in normalized
            or ("smtp" in normalized and ("pass" in normalized or "auth" in normalized))
        ):
            raise ValueError("Credential settings must not be stored in app_settings")
        return normalized
