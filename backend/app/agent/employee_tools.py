"""Validated, database-backed tools available to the employee agent."""

from collections.abc import Callable
from dataclasses import dataclass
from datetime import date
import json
import logging
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.ai.ollama_client import AIServiceError
from app.agent.date_agent import get_today
from app.agent.decision_agent import evaluate_license
from app.agent.monitor_agent import get_license_records
from app.config import settings
from app.database.models import (
    AgentExecution,
    Employee,
    EmployeeChangeHistory,
    ImportHistory,
    License,
    RenewalHistory,
    normalize_license_key,
    normalize_license_name,
)
from app.services.ai_content_service import (
    generate_forecast_summary,
    generate_manager_email_copy,
)
from app.services.employee_management_service import (
    EmployeeManagementError,
    add_employee_with_licenses,
    get_employee,
    list_employees,
    renew_license,
    update_employee,
)
from app.services.excel_service import (
    import_license_workbook,
    preview_license_workbook_mapping,
)
from app.services.master_excel_service import export_master_workbook
from app.services.notification_service import (
    send_due_license_notifications,
)


logger = logging.getLogger(__name__)


class ToolArguments(BaseModel):
    model_config = ConfigDict(extra="forbid")


class EmployeeIdArguments(ToolArguments):
    employee_id: str = Field(min_length=1, max_length=128)


class ListEmployeesArguments(ToolArguments):
    search: str | None = Field(default=None, max_length=255)


class LicenseInput(ToolArguments):
    license_name: str = Field(min_length=1, max_length=255)
    license_key: str | None = Field(default=None, max_length=255)
    start_date: date
    end_date: date


class AddEmployeeArguments(EmployeeIdArguments):
    employee_name: str = Field(min_length=1, max_length=255)
    department: str | None = Field(default=None, max_length=255)
    licenses: list[LicenseInput] = Field(min_length=1, max_length=100)


class UpdateEmployeeArguments(EmployeeIdArguments):
    employee_name: str | None = Field(default=None, min_length=1, max_length=255)
    department: str | None = Field(default=None, max_length=255)


class EmptyArguments(ToolArguments):
    pass


class ExpiryDateArguments(ToolArguments):
    end_date: date


class RenewLicenseArguments(ToolArguments):
    employee_id: str = Field(min_length=1, max_length=128)
    license_name: str = Field(min_length=1, max_length=255)
    new_end_date: date


class ForecastArguments(ToolArguments):
    months: int = Field(default=3, ge=1, le=3)


class ExcelMappingArguments(ToolArguments):
    worksheet_name: str = Field(
        min_length=1,
        max_length=255,
        description="Exact name of the worksheet containing the header row.",
    )
    employee_id_column: str = Field(
        min_length=1,
        max_length=255,
        description="Header for the employee or staff identifier.",
    )
    employee_name_column: str = Field(
        min_length=1,
        max_length=255,
        description="Header for the employee's name.",
    )
    department_column: str | None = Field(
        default=None,
        max_length=255,
        description=(
            "Exact header for department, team, or business unit when identified; "
            "otherwise use null."
        ),
    )
    license_identity_column: str = Field(
        min_length=1,
        max_length=255,
        description="Exact header identifying the license or subscription.",
    )
    license_identity_type: Literal["license_name", "license_key"] = Field(
        description=(
            "Use license_name for a product or license title; use license_key "
            "for an identifier or subscription key."
        ),
    )
    start_date_column: str = Field(
        min_length=1,
        max_length=255,
        description="Header for the license start or effective/valid-from date.",
    )
    end_date_column: str = Field(
        min_length=1,
        max_length=255,
        description="Header for the license end, expiry, or valid-until date.",
    )


class ClarificationArguments(ToolArguments):
    question: str = Field(min_length=1, max_length=1000)


class RejectArguments(ToolArguments):
    reason: str = Field(min_length=1, max_length=1000)


@dataclass(frozen=True)
class UploadedExcel:
    filename: str
    content: bytes
    field_mapping: dict[str, str] | None = None
    worksheet_name: str | None = None


@dataclass(frozen=True)
class ToolContext:
    session: Session
    confirmed: bool
    allow_email_send: bool = False
    uploaded_excel: UploadedExcel | None = None
    today: date | None = None


@dataclass(frozen=True)
class ToolOutcome:
    result: dict[str, Any]
    database_changes: str = "none"
    master_excel_changes: str = "none"
    email_result: str = "not_requested"
    verification_status: str = "VERIFIED"


@dataclass(frozen=True)
class ToolDefinition:
    name: str
    description: str
    arguments_model: type[ToolArguments]
    execute: Callable[[ToolContext, BaseModel], ToolOutcome]

    def ollama_schema(self) -> dict[str, object]:
        return {
            "type": "function",
            "function": {
                "name": self.name,
                "description": self.description,
                "parameters": self.arguments_model.model_json_schema(),
            },
        }


def _today(context: ToolContext) -> date:
    return context.today or get_today()


def _date_fields(record: License) -> dict[str, str]:
    return {
        "start_date": record.start_date.isoformat(),
        "end_date": record.end_date.isoformat(),
    }


def _get_employee(context: ToolContext, arguments: BaseModel) -> ToolOutcome:
    employee_id = EmployeeIdArguments.model_validate(arguments.model_dump()).employee_id
    employee = get_employee(context.session, employee_id)
    if employee is None:
        return ToolOutcome(
            result={"found": False, "employee_id": employee_id},
            verification_status="VERIFIED",
        )
    return ToolOutcome(result={"found": True, **employee})


def _list_employees(context: ToolContext, arguments: BaseModel) -> ToolOutcome:
    search = ListEmployeesArguments.model_validate(arguments.model_dump()).search
    employees = list_employees(context.session)
    if search:
        term = search.casefold().strip()
        employees = [
            employee
            for employee in employees
            if term
            in " ".join(
                filter(
                    None,
                    (
                        employee["employee_id"],
                        employee["employee_name"],
                        employee["department"],
                    ),
                )
            ).casefold()
        ]
    return ToolOutcome(result={"employees": employees, "count": len(employees)})


def _add_employee(context: ToolContext, arguments: BaseModel) -> ToolOutcome:
    args = AddEmployeeArguments.model_validate(arguments.model_dump())
    employee = add_employee_with_licenses(
        context.session,
        employee_id=args.employee_id,
        employee_name=args.employee_name,
        department=args.department,
        licenses=[license_data.model_dump() for license_data in args.licenses],
        source="ai_agent",
    )
    verified = get_employee(context.session, args.employee_id)
    if verified is None or verified != employee:
        raise RuntimeError("The added employee could not be verified in SQLite.")
    export = export_master_workbook(context.session)
    if export["records"] < len(verified["licenses"]):
        raise RuntimeError("The added employee did not verify in Master Excel.")
    return ToolOutcome(
        result={"saved": True, "employee": verified},
        database_changes="employee and license records inserted",
        master_excel_changes=f"updated and verified ({export['records']} license rows)",
    )


def _update_employee(context: ToolContext, arguments: BaseModel) -> ToolOutcome:
    args = UpdateEmployeeArguments.model_validate(arguments.model_dump())
    before = get_employee(context.session, args.employee_id)
    if before is None:
        raise EmployeeManagementError("Employee not found.")
    if args.employee_name is None and args.department is None:
        raise EmployeeManagementError("At least one employee field must be provided.")
    context.session.rollback()
    update_employee(
        context.session,
        employee_id=args.employee_id,
        employee_name=args.employee_name,
        department=args.department,
        source="ai_agent",
    )
    after = get_employee(context.session, args.employee_id)
    if after is None:
        raise RuntimeError("The employee could not be verified after update.")
    changed = before != after
    export = export_master_workbook(context.session) if changed else None
    return ToolOutcome(
        result={"saved": True, "employee": after},
        database_changes="employee details updated" if changed else "no changes",
        master_excel_changes=(
            f"updated and verified ({export['records']} license rows)"
            if export
            else "unchanged"
        ),
    )


def _import_employee_excel(context: ToolContext, _: BaseModel) -> ToolOutcome:
    upload = context.uploaded_excel
    if upload is None:
        return ToolOutcome(
            result={
                "imported": False,
                "needs_file": True,
                "message": "Attach an .xlsx workbook to run the validated import.",
            },
            verification_status="NOT_EXECUTED",
        )
    summary = import_license_workbook(
        context.session,
        upload.filename,
        upload.content,
        field_mapping=upload.field_mapping,
        worksheet_name=upload.worksheet_name,
    )
    import_record = context.session.get(
        ImportHistory,
        summary["import_history_id"],
    )
    if import_record is None:
        raise RuntimeError("The Excel import history could not be verified.")
    return ToolOutcome(
        result={"imported": True, **summary},
        database_changes=(
            f"{summary['inserted_rows']} inserted, {summary['updated_rows']} updated, "
            f"{summary['unchanged_rows']} unchanged"
        ),
        master_excel_changes="updated after database commit and verified",
    )


def _preview_employee_excel_mapping(
    context: ToolContext,
    arguments: BaseModel,
) -> ToolOutcome:
    upload = context.uploaded_excel
    if upload is None:
        raise EmployeeManagementError(
            "Attach an .xlsx workbook to preview its column mapping."
        )
    args = ExcelMappingArguments.model_validate(arguments.model_dump())
    field_mapping = {
        "employee_id": args.employee_id_column,
        "employee_name": args.employee_name_column,
        "start_date": args.start_date_column,
        "end_date": args.end_date_column,
        args.license_identity_type: args.license_identity_column,
    }
    if args.department_column:
        field_mapping["department"] = args.department_column
    preview = preview_license_workbook_mapping(
        upload.filename,
        upload.content,
        worksheet_name=args.worksheet_name,
        field_mapping=field_mapping,
    )
    return ToolOutcome(
        result=preview,
        verification_status="VERIFIED" if preview["valid"] else "INPUT_INVALID",
    )


def _export_master_excel(context: ToolContext, _: BaseModel) -> ToolOutcome:
    export = export_master_workbook(context.session)
    return ToolOutcome(
        result={"export": export},
        master_excel_changes=(
            f"generated and verified {export['records']} current license rows "
            f"and {export['renewal_history_rows']} renewal-history rows"
        ),
    )


def _get_license_records(context: ToolContext, _: BaseModel) -> ToolOutcome:
    records = context.session.execute(
        select(License, Employee.department)
        .outerjoin(Employee, Employee.employee_id == License.employee_id)
        .order_by(License.employee_id, License.license_name, License.id)
    ).all()
    result = []
    today = _today(context)
    for license_record, department in records:
        decision = (
            evaluate_license({"end_date": license_record.end_date}, today)
            if license_record.active
            else None
        )
        result.append(
            {
                "license_id": license_record.id,
                "employee_id": license_record.employee_id,
                "employee_name": license_record.employee_name,
                "department": department,
                "license_name": license_record.license_name,
                **_date_fields(license_record),
                "active": license_record.active,
                "alert_date": (
                    decision["alert_date"].isoformat() if decision else None
                ),
                "status": (
                    "DUE TODAY"
                    if decision and decision["status"] == "DUE"
                    else decision["status"] if decision else "INACTIVE"
                ),
            }
        )
    return ToolOutcome(result={"records": result, "count": len(result)})


def _calculate_expiry_status(context: ToolContext, arguments: BaseModel) -> ToolOutcome:
    end_date = ExpiryDateArguments.model_validate(arguments.model_dump()).end_date
    decision = evaluate_license({"end_date": end_date}, _today(context))
    return ToolOutcome(
        result={
            "end_date": end_date.isoformat(),
            "alert_date": decision["alert_date"].isoformat(),
            "status": (
                "DUE TODAY" if decision["status"] == "DUE" else decision["status"]
            ),
            "days_remaining": (end_date - _today(context)).days,
            "notification_eligible": decision["status"] == "DUE",
        }
    )


def _find_license(
    context: ToolContext,
    employee_id: str,
    license_name: str,
) -> License:
    expected_name = normalize_license_name(license_name)
    expected_key = normalize_license_key(license_name)
    matches = [
        record
        for record in context.session.scalars(
            select(License).where(License.employee_id == employee_id)
        ).all()
        if normalize_license_name(record.license_name) == expected_name
        or normalize_license_key(record.license_key) == expected_key
    ]
    if not matches:
        if context.session.get(Employee, employee_id) is None:
            raise EmployeeManagementError(
                f"Employee '{employee_id}' was not found."
            )
        raise EmployeeManagementError(
            f"No license named '{license_name}' was found for employee "
            f"'{employee_id}'."
        )
    if len(matches) > 1:
        raise EmployeeManagementError(
            "More than one license matches; provide a more specific license name."
        )
    return matches[0]


def renewal_confirmation_preview(
    context: ToolContext,
    arguments: BaseModel,
) -> dict[str, str]:
    args = RenewLicenseArguments.model_validate(arguments.model_dump())
    current = _find_license(context, args.employee_id, args.license_name)
    if args.new_end_date < current.start_date:
        raise EmployeeManagementError(
            "End date must be on or after the license start date."
        )
    if args.new_end_date < current.end_date:
        raise EmployeeManagementError(
            "A renewal end date must be on or after the current expiry date."
        )
    return {
        "employee_id": current.employee_id,
        "license_name": current.license_name,
        "current_end_date": current.end_date.isoformat(),
        "proposed_end_date": args.new_end_date.isoformat(),
    }


def _renew_license(context: ToolContext, arguments: BaseModel) -> ToolOutcome:
    args = RenewLicenseArguments.model_validate(arguments.model_dump())
    current = _find_license(context, args.employee_id, args.license_name)
    old_end_date = current.end_date
    license_key = current.license_key
    context.session.rollback()
    saved = renew_license(
        context.session,
        employee_id=args.employee_id,
        license_key=license_key,
        new_end_date=args.new_end_date,
        source="ai_agent",
    )
    verified = context.session.get(License, saved.id)
    history = context.session.scalar(
        select(RenewalHistory)
        .where(RenewalHistory.license_id == saved.id)
        .order_by(RenewalHistory.id.desc())
        .limit(1)
    )
    if verified is None or verified.end_date != args.new_end_date:
        raise RuntimeError("The renewal could not be verified in SQLite.")
    if args.new_end_date != old_end_date and (
        history is None
        or history.old_end_date != old_end_date
        or history.new_end_date != args.new_end_date
    ):
        raise RuntimeError("Renewal history could not be verified.")
    export = export_master_workbook(context.session)
    return ToolOutcome(
        result={
            "renewed": args.new_end_date != old_end_date,
            "employee_id": verified.employee_id,
            "license_name": verified.license_name,
            "old_end_date": old_end_date.isoformat(),
            "new_end_date": verified.end_date.isoformat(),
            "renewal_history_id": history.id if history else None,
        },
        database_changes=(
            "expiry updated and renewal history verified"
            if args.new_end_date != old_end_date
            else "expiry unchanged; no renewal-history row added"
        ),
        master_excel_changes=f"updated and verified ({export['records']} license rows)",
    )


def _add_month(year: int, month: int, offset: int) -> tuple[int, int]:
    month_index = year * 12 + month - 1 + offset
    return month_index // 12, month_index % 12 + 1


def _monthly_forecast(context: ToolContext, arguments: BaseModel) -> ToolOutcome:
    args = ForecastArguments.model_validate(arguments.model_dump())
    today = _today(context)
    records = get_license_records(context.session)
    months: list[dict[str, Any]] = []
    for offset in range(1, args.months + 1):
        year, month = _add_month(today.year, today.month, offset)
        month_start = date(year, month, 1)
        next_year, next_month = _add_month(year, month, 1)
        month_end = date(next_year, next_month, 1)
        expiring = [
            {
                "employee_id": record["employee_id"],
                "employee_name": record["employee_name"],
                "department": record.get("department"),
                "license_name": record["license_name"],
                "end_date": record["end_date"].isoformat(),
            }
            for record in records
            if month_start <= record["end_date"] < month_end
        ]
        months.append(
            {
                "month": month_start.strftime("%Y-%m"),
                "known_expiry_count": len(expiring),
                "licenses": expiring,
            }
        )

    counts = [month["known_expiry_count"] for month in months]
    try:
        ai_summary = generate_forecast_summary(counts).summary
        ai_summary_status = "generated_and_validated"
    except AIServiceError as exc:
        logger.warning(
            "Forecast summary generation failed (%s).",
            type(exc).__name__,
        )
        ai_summary = None
        ai_summary_status = f"failed:{type(exc).__name__}"

    horizons = {
        f"next_{offset}_month{'s' if offset != 1 else ''}": sum(counts[:offset])
        for offset in range(1, len(counts) + 1)
    }
    return ToolOutcome(
        result={
            "as_of": today.isoformat(),
            "monthly_known_expiry_counts": months,
            "horizon_totals": horizons,
            "statistical_forecast_available": False,
            "limitation": (
                "These are actual expiry dates already stored in SQLite. "
                "There is insufficient renewal-outcome history for a statistical "
                "forecast; no new expiry dates were predicted."
            ),
            "ai_summary": ai_summary,
            "ai_summary_status": ai_summary_status,
        },
    )


def _due_email_records(context: ToolContext) -> list[dict[str, object]]:
    today = _today(context)
    records = get_license_records(context.session)
    due = []
    for record in records:
        decision = evaluate_license(record, today)
        if decision["status"] == "DUE":
            due.append(
                {
                    "employee_id": record["employee_id"],
                    "employee_name": record["employee_name"],
                    "department": record.get("department"),
                    "license_name": record["license_name"],
                    "start_date": record["start_date"].isoformat(),
                    "end_date": record["end_date"].isoformat(),
                    "alert_date": decision["alert_date"].isoformat(),
                    "days_remaining": (
                        record["end_date"] - today
                    ).days,
                }
            )
    return due


def _generate_manager_email(
    context: ToolContext,
    _: BaseModel,
) -> ToolOutcome:
    due_records = _due_email_records(context)
    if not due_records:
        return ToolOutcome(
            result={"generated": False, "due_count": 0, "message": "No DUE TODAY licenses."}
        )
    copy = generate_manager_email_copy(
        due_records,
    )
    return ToolOutcome(
        result={
            "generated": True,
            "subject": copy.subject,
            "introduction": copy.introduction,
            "recipient": settings.PROJECT_MANAGER_EMAIL,
            "cc": [],
            "bcc": [],
            "records": due_records,
            "due_count": len(due_records),
        }
    )


def _send_manager_email(context: ToolContext, _: BaseModel) -> ToolOutcome:
    if not context.confirmed or not context.allow_email_send:
        raise EmployeeManagementError(
            "Email delivery requires explicit confirmation and allow_email_send approval."
        )
    summary = send_due_license_notifications(
        today_provider=lambda: _today(context),
        session_factory=_session_factory_for(context.session),
    )
    sent = summary.sent > 0
    return ToolOutcome(
        result={
            "sent": sent,
            "failed": summary.failed,
            "skipped": summary.skipped,
            "due": summary.due,
            "disabled": summary.disabled,
            "recipient": settings.PROJECT_MANAGER_EMAIL,
        },
        database_changes=(
            "alert and email audit history recorded"
            if sent or summary.failed
            else "none"
        ),
        email_result=(
            "SENT" if sent else "FAILED" if summary.failed else "NOT_SENT"
        ),
        verification_status="VERIFIED" if summary.failed == 0 else "FAILED",
    )


def _session_factory_for(session: Session):
    bind = session.get_bind()
    from sqlalchemy.orm import sessionmaker

    factory = sessionmaker(
        bind=bind,
        autoflush=False,
        expire_on_commit=False,
        info=dict(session.info),
    )
    return factory


def _execution_history(context: ToolContext, _: BaseModel) -> ToolOutcome:
    executions = context.session.scalars(
        select(AgentExecution).order_by(AgentExecution.started_at.desc()).limit(50)
    ).all()
    history = [
        {
            "id": row.id,
            "user_input": row.user_input,
            "model_name": row.model_name,
            "model_called": row.model_called,
            "model_call_status": row.model_call_status,
            "ai_response": row.ai_response,
            "selected_tool": row.selected_tool,
            "tool_input": row.tool_input_json,
            "tool_execution_result": row.tool_execution_result,
            "database_changes": row.database_changes,
            "master_excel_changes": row.master_excel_changes,
            "email_result": row.email_result,
            "verification_status": row.verification_status,
            "started_at": row.started_at.isoformat(),
            "finished_at": row.finished_at.isoformat() if row.finished_at else None,
        }
        for row in executions
    ]
    return ToolOutcome(result={"executions": history, "count": len(history)})


def _change_history(context: ToolContext, _: BaseModel) -> ToolOutcome:
    records = context.session.scalars(
        select(EmployeeChangeHistory)
        .order_by(EmployeeChangeHistory.changed_at.desc())
        .limit(100)
    ).all()
    return ToolOutcome(
        result={
            "changes": [
                {
                    "id": record.id,
                    "employee_id": record.employee_id,
                    "license_id": record.license_id,
                    "entity_type": record.entity_type,
                    "changes": json.loads(record.changes_json),
                    "source": record.source,
                    "changed_at": record.changed_at.isoformat(),
                }
                for record in records
            ],
            "count": len(records),
        }
    )


def _clarify(_: ToolContext, arguments: BaseModel) -> ToolOutcome:
    question = ClarificationArguments.model_validate(
        arguments.model_dump()
    ).question
    return ToolOutcome(
        result={"clarification_required": True, "question": question},
        verification_status="NOT_EXECUTED",
    )


def _reject(_: ToolContext, arguments: BaseModel) -> ToolOutcome:
    reason = RejectArguments.model_validate(arguments.model_dump()).reason
    return ToolOutcome(
        result={"rejected": True, "reason": reason},
        verification_status="NOT_EXECUTED",
    )


TOOL_DEFINITIONS = [
    ToolDefinition(
        "get_employee",
        "Retrieve one employee and all associated licenses by stable Employee ID.",
        EmployeeIdArguments,
        _get_employee,
    ),
    ToolDefinition(
        "list_employees",
        "List employees, optionally filtered by employee ID, name, or department.",
        ListEmployeesArguments,
        _list_employees,
    ),
    ToolDefinition(
        "add_employee",
        "Add one employee and one or more validated licenses to SQLite and Master "
        "Excel. Duplicate identity is Employee ID plus normalized license name "
        "plus end date; an existing match is rejected without changing records.",
        AddEmployeeArguments,
        _add_employee,
    ),
    ToolDefinition(
        "update_employee",
        "Update an existing employee's name or department; requires explicit user confirmation.",
        UpdateEmployeeArguments,
        _update_employee,
    ),
    ToolDefinition(
        "import_employee_excel",
        "Import an attached Excel workbook with validation, safe merge, history, and export.",
        EmptyArguments,
        _import_employee_excel,
    ),
    ToolDefinition(
        "preview_employee_excel_mapping",
        "Infer employee identity, license identity, and date mappings from the attached "
        "workbook headers. Optionally map department when identified. Validate every "
        "row without importing.",
        ExcelMappingArguments,
        _preview_employee_excel_mapping,
    ),
    ToolDefinition(
        "export_master_excel",
        "Regenerate and verify the current Master Excel workbook from SQLite.",
        EmptyArguments,
        _export_master_excel,
    ),
    ToolDefinition(
        "get_license_records",
        "Read employee/license records and deterministic expiry status from SQLite.",
        EmptyArguments,
        _get_license_records,
    ),
    ToolDefinition(
        "calculate_expiry_status",
        "Calculate alert date and monitoring classification using deterministic Python rules.",
        ExpiryDateArguments,
        _calculate_expiry_status,
    ),
    ToolDefinition(
        "renew_license",
        "Renew one uniquely matched employee license. The user only needs to "
        "provide employee ID, license name, and the new end date; retrieve the "
        "current expiry from SQLite through the backend. Do not ask the user for "
        "the current expiry or unrelated conditions. Ask for clarification only "
        "when the employee/license match is ambiguous. The backend requires "
        "confirmation before writing and records renewal history.",
        RenewLicenseArguments,
        _renew_license,
    ),
    ToolDefinition(
        "get_monthly_expiry_forecast",
        "Count actual known expiries over the next one to three calendar months and summarize via AI.",
        ForecastArguments,
        _monthly_forecast,
    ),
    ToolDefinition(
        "generate_manager_email",
        "Prepare a draft for the configured Project Manager using actual DUE TODAY "
        "records retrieved from SQLite. Takes an empty arguments object and never "
        "sends email.",
        EmptyArguments,
        _generate_manager_email,
    ),
    ToolDefinition(
        "send_manager_email",
        "Send one consolidated DUE TODAY email only to the configured Project "
        "Manager; takes an empty arguments object and requires explicit "
        "confirmation and backend authorization. If the user explicitly "
        "requests delivery, select this tool even when a test uses a mock SMTP "
        "transport; the backend controls the actual delivery.",
        EmptyArguments,
        _send_manager_email,
    ),
    ToolDefinition(
        "get_agent_execution_history",
        "Read recent agent model and tool execution audit records.",
        EmptyArguments,
        _execution_history,
    ),
    ToolDefinition(
        "get_employee_change_history",
        "Read employee and license field changes with their old and new values.",
        EmptyArguments,
        _change_history,
    ),
    ToolDefinition(
        "ask_clarification",
        "Ask the user for missing or ambiguous required information without changing data.",
        ClarificationArguments,
        _clarify,
    ),
    ToolDefinition(
        "reject_request",
        "Reject an unsupported or unsafe request without changing data.",
        RejectArguments,
        _reject,
    ),
]

TOOL_BY_NAME = {tool.name: tool for tool in TOOL_DEFINITIONS}
OLLAMA_TOOLS = [tool.ollama_schema() for tool in TOOL_DEFINITIONS]
ALWAYS_AVAILABLE_TOOL_NAMES = frozenset({"ask_clarification", "reject_request"})


CONFIRMATION_REQUIRED_TOOLS = {
    "update_employee",
    "renew_license",
    "send_manager_email",
}


def tool_schemas_for_request(
    user_input: str,
    *,
    has_uploaded_excel: bool = False,
    allowed_tool_names: tuple[str, ...] | None = None,
) -> list[dict[str, object]]:
    """Keep the model's choices relevant while preserving safe fallbacks."""
    if allowed_tool_names is not None:
        unknown_names = set(allowed_tool_names) - TOOL_BY_NAME.keys()
        if unknown_names:
            raise ValueError(
                "Unknown allowed tool name(s): " + ", ".join(sorted(unknown_names))
            )
        selected_names = set(allowed_tool_names)
    else:
        prompt = " ".join(user_input.casefold().split())
        selected_names: set[str] | None = None

        if any(term in prompt for term in ("email", "e-mail", "project manager")):
            if any(
                term in prompt
                for term in ("draft", "prepare", "generate", "reminder")
            ) and not any(
                term in prompt
                for term in ("send the email", "send this email", "deliver the email")
            ):
                selected_names = {"generate_manager_email"}
            elif any(term in prompt for term in ("send", "deliver")) and not any(
                term in prompt
                for term in ("do not send", "don't send", "never send")
            ):
                selected_names = {"send_manager_email"}
            else:
                selected_names = {"generate_manager_email", "send_manager_email"}
        elif any(
            term in prompt
            for term in ("excel", "spreadsheet", "workbook", "column mapping")
        ) or has_uploaded_excel:
            if any(
                term in prompt
                for term in ("preview", "mapping", "map column", "map header")
            ):
                selected_names = {"preview_employee_excel_mapping"}
            elif any(term in prompt for term in ("import", "upload")):
                selected_names = {"import_employee_excel"}
            else:
                selected_names = {
                    "preview_employee_excel_mapping",
                    "import_employee_excel",
                }
        elif any(term in prompt for term in ("renew", "renewal")):
            selected_names = {"renew_license"}
        elif "duplicate" in prompt or any(
            term in prompt
            for term in ("add employee", "new employee", "add license")
        ) or (
            "add " in prompt
            and any(term in prompt for term in ("employee", "license"))
        ):
            selected_names = {"add_employee"}
        elif any(
            term in prompt
            for term in ("forecast", "predict", "monthly expiry", "expiry counts")
        ):
            selected_names = {"get_monthly_expiry_forecast"}
        elif any(
            term in prompt
            for term in ("license records", "all licenses", "list licenses")
        ):
            selected_names = {"get_license_records"}
        elif "export" in prompt and ("excel" in prompt or "workbook" in prompt):
            selected_names = {"export_master_excel"}
        elif any(term in prompt for term in ("employee history", "change history")):
            selected_names = {"get_employee_change_history"}
        elif "execution history" in prompt or "agent history" in prompt:
            selected_names = {"get_agent_execution_history"}
        elif any(term in prompt for term in ("find employee", "get employee", "employee details")):
            selected_names = {"get_employee"}
        elif any(term in prompt for term in ("list employees", "find employees")):
            selected_names = {"list_employees"}

        if selected_names is None:
            selected_names = set(TOOL_BY_NAME)

    selected_names.update(ALWAYS_AVAILABLE_TOOL_NAMES)
    return [
        tool.ollama_schema()
        for tool in TOOL_DEFINITIONS
        if tool.name in selected_names
    ]


def tool_arguments(
    tool: ToolDefinition,
    arguments: dict[str, object],
) -> BaseModel:
    return tool.arguments_model.model_validate(arguments)


def execute_tool(
    tool: ToolDefinition,
    context: ToolContext,
    arguments: BaseModel,
) -> ToolOutcome:
    return tool.execute(context, arguments)
