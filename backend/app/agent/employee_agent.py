"""Model-orchestrated employee agent with a Pydantic-validated tool boundary."""

from datetime import date
import json
import logging

from pydantic import ValidationError
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.ai.ollama_client import (
    AIConfigurationError,
    AIInvalidResponseError,
    AIReadTimeoutError,
    AIServiceError,
    AIToolCall,
    ask_ai_for_tool_call,
)
from app.agent.employee_tools import (
    ALWAYS_AVAILABLE_TOOL_NAMES,
    CONFIRMATION_REQUIRED_TOOLS,
    ToolContext,
    ToolOutcome,
    UploadedExcel,
    TOOL_BY_NAME,
    execute_tool,
    renewal_confirmation_preview,
    tool_schemas_for_request,
    tool_arguments,
)
from app.config import settings
from app.database.models import AgentExecution, utc_now
from app.services.employee_management_service import (
    DuplicateEmployeeLicenseError,
    EmployeeManagementError,
)
from app.services.excel_service import (
    ExcelUploadError,
    inspect_excel_headers,
)
from app.services.notification_service import (
    EmailDeliveryError,
    NotificationServiceError,
)


logger = logging.getLogger(__name__)
_SYSTEM_PROMPT = (
    "You are the LicenseIQ employee and license agent. Choose exactly one "
    "available tool for the user's request. Never write SQL or invent database "
    "facts. Use ask_clarification for missing mandatory fields, ambiguous "
    "employee/license matches, or unresolved column mapping. Use reject_request "
    "for unsupported or unsafe requests. The backend enforces confirmation for "
    "employee updates, renewals, and email sends. For a renewal, when employee "
    "ID, license name, and new end date are supplied, select renew_license. The "
    "user does not need to supply the current expiry; the backend retrieves it "
    "from SQLite and presents it with the proposed expiry before asking for "
    "confirmation. Do not ask about restrictions or conditions unless SQLite "
    "matching or an actual business rule reveals an ambiguity. If multiple "
    "licenses match, ask which one; if no matching employee/license exists, "
    "report that clearly. Never invent current expiry dates or database facts. "
    "Do not select send_manager_email unless the user clearly asks to send a "
    "message. For imports, use only the attached workbook and do not claim "
    "invalid rows were imported. Format all date values passed to tools as ISO "
    "8601 date-only strings (YYYY-MM-DD), converting user-provided dates from "
    "other formats before selecting a tool. For a clear employee-add or "
    "duplicate-add request, choose add_employee, not an Excel mapping tool. "
    "Duplicate identity is Employee ID plus normalized license name plus end "
    "date; the backend rejects an existing match without changing it. The "
    "backend reads all database facts; never pass invented records. For an "
    "explicit request to prepare a Project Manager email draft, choose "
    "generate_manager_email without asking for confirmation or requesting "
    "employee details: the backend retrieves due-today records from SQLite and "
    "uses the configured Project Manager as the only recipient. A draft does "
    "not send email. Use send_manager_email only when the user explicitly "
    "requests delivery; a mock or test SMTP transport does not cancel an "
    "explicit send request. The backend still requires confirmation and "
    "authorization, and only a successful tool result proves delivery. "
    "No-argument tools must receive an empty object. For a request involving "
    "multiple operations, select one next operation only; ask for clarification "
    "when required facts are genuinely missing."
)


def _json_text(value: object) -> str:
    return json.dumps(value, ensure_ascii=False, default=str)


def _report(
    *,
    ai_model_called: bool | None,
    tool_executed: bool | None,
    database_updated: bool | None,
    excel_updated: bool | None,
    email_sent: bool | None,
    final_verification: str,
    ai_request_attempted: bool | None = None,
    ai_http_response_received: bool | None = None,
    ai_model_completed: bool | None = None,
) -> dict[str, str]:
    def label(value: bool | None) -> str:
        return "UNKNOWN" if value is None else "YES" if value else "NO"

    return {
        "AI MODEL CALLED": label(ai_model_called),
        "AI REQUEST ATTEMPTED": label(ai_request_attempted),
        "AI HTTP RESPONSE RECEIVED": label(ai_http_response_received),
        "AI MODEL COMPLETED": label(ai_model_completed),
        "TOOL EXECUTED": label(tool_executed),
        "DATABASE UPDATED": label(database_updated),
        "EXCEL UPDATED": label(excel_updated),
        "EMAIL SENT": label(email_sent),
        "FINAL VERIFICATION": final_verification,
    }


def _finish_execution(
    session: Session,
    execution: AgentExecution,
    *,
    response: str,
    result: dict[str, object] | None = None,
    database_changes: str = "none",
    master_excel_changes: str = "none",
    email_result: str = "not_requested",
    verification_status: str,
    tool_executed: bool = False,
    model_call: AIToolCall | None = None,
) -> dict[str, object]:
    execution.tool_execution_result = (
        _json_text(result) if result is not None else response
    )
    execution.database_changes = database_changes
    execution.master_excel_changes = master_excel_changes
    execution.email_result = email_result
    execution.verification_status = verification_status
    execution.finished_at = utc_now()
    session.commit()

    database_updated = (
        None
        if database_changes == "unknown"
        else database_changes not in {"none", "no changes"}
    )
    excel_updated = (
        None
        if master_excel_changes == "unknown"
        else master_excel_changes not in {"none", "unchanged"}
    )
    email_sent = (
        None
        if email_result == "unknown"
        else email_result == "SENT"
    )
    return {
        "execution_id": execution.id,
        "model_name": execution.model_name,
        "model_call_status": execution.model_call_status,
        "actual_model_name": (
            model_call.actual_model_name if model_call is not None else None
        ),
        "model_latency_ms": (
            round(model_call.elapsed_seconds * 1000)
            if model_call is not None
            else None
        ),
        "ollama_endpoint": (
            model_call.endpoint if model_call is not None else None
        ),
        "ai_request_attempted": True,
        "ai_http_response_received": True,
        "ai_model_completed": True,
        "tool_selected": execution.selected_tool,
        "tool_executed": tool_executed,
        "response": response,
        "result": result,
        "report": _report(
            ai_model_called=execution.model_called,
            ai_request_attempted=True,
            ai_http_response_received=True,
            ai_model_completed=True,
            tool_executed=tool_executed,
            database_updated=database_updated,
            excel_updated=excel_updated,
            email_sent=email_sent,
            final_verification=verification_status,
        ),
    }


def _clarification_for_validation(error: ValidationError) -> str:
    missing = [
        ".".join(str(part) for part in issue["loc"])
        for issue in error.errors()
        if issue["type"] == "missing"
    ]
    if missing:
        return "Please provide the following required information: " + ", ".join(
            missing
        )
    return "The selected operation has invalid or ambiguous fields. Please clarify the requested values."


def run_employee_agent(
    session: Session,
    user_input: str,
    *,
    confirmed: bool = False,
    allow_email_send: bool = False,
    uploaded_excel: UploadedExcel | None = None,
    today: date | None = None,
    allowed_tool_names: tuple[str, ...] | None = None,
) -> dict[str, object]:
    """Call Ollama for one tool selection, validate it, execute, and verify."""
    prompt = user_input.strip()
    if not prompt:
        raise ValueError("user_input is required.")
    if len(prompt) > 10_000:
        raise ValueError("user_input cannot exceed 10,000 characters.")

    execution = AgentExecution(
        user_input=prompt,
        model_name=settings.OLLAMA_MODEL,
        model_called=False,
        model_call_status="pending",
        ai_response="",
        verification_status="PENDING",
    )
    session.add(execution)
    session.commit()

    model_prompt = prompt
    if uploaded_excel is not None:
        try:
            worksheet_metadata = inspect_excel_headers(
                uploaded_excel.filename,
                uploaded_excel.content,
            )
        except ExcelUploadError as exc:
            execution.model_call_status = "not_called"
            execution.ai_response = f"Workbook inspection failed: {exc.message}"
            execution.verification_status = "INPUT_INVALID"
            execution.finished_at = utc_now()
            session.commit()
            return {
                "execution_id": execution.id,
                "model_name": execution.model_name,
                "model_call_status": execution.model_call_status,
                "response": exc.message,
                "result": None,
                "report": _report(
                    ai_model_called=False,
                    ai_request_attempted=False,
                    ai_http_response_received=False,
                    ai_model_completed=False,
                    tool_executed=False,
                    database_updated=False,
                    excel_updated=False,
                    email_sent=False,
                    final_verification="INPUT_INVALID",
                ),
            }
        model_prompt += (
            "\nAttached Excel worksheet names and column headers (no row values): "
            + _json_text(worksheet_metadata)
        )

    try:
        tool_call = ask_ai_for_tool_call(
            model_prompt,
            _SYSTEM_PROMPT,
            tool_schemas_for_request(
                model_prompt,
                has_uploaded_excel=uploaded_excel is not None,
                allowed_tool_names=allowed_tool_names,
            ),
        )
    except AIServiceError as exc:
        if isinstance(exc, AIReadTimeoutError):
            safe_error_message = (
                f"Ollama read timeout after "
                f"{round(exc.elapsed_seconds * 1000)} ms at {exc.endpoint}."
            )
        elif isinstance(exc, AIConfigurationError):
            safe_error_message = "AI analysis is disabled or misconfigured."
        elif isinstance(exc, AIInvalidResponseError):
            safe_error_message = "Ollama returned an invalid model response."
        else:
            safe_error_message = "AI analysis is unavailable."
        execution.model_name = exc.actual_model_name or settings.OLLAMA_MODEL
        execution.model_called = exc.model_completed
        execution.model_call_status = (
            "not_called"
            if isinstance(exc, AIConfigurationError)
            else "read_timeout"
            if isinstance(exc, AIReadTimeoutError)
            else (exc.response_status or "invalid_response").casefold()
            if isinstance(exc, AIInvalidResponseError)
            else "failed"
        )
        execution.ai_response = exc.raw_response or (
            f"Model request failed: {type(exc).__name__}"
        )
        execution.verification_status = "AI_FAILED"
        execution.finished_at = utc_now()
        session.commit()
        response: dict[str, object] = {
            "execution_id": execution.id,
            "model_name": execution.model_name,
            "actual_model_name": exc.actual_model_name,
            "model_call_status": execution.model_call_status,
            "response": (
                exc.model_response_text
                if exc.response_status == "NO_TOOL_CALL"
                and exc.model_response_text
                else "The AI agent could not select an operation; no tool was executed."
            ),
            "result": {
                "error": (
                    "no_tool_call"
                    if exc.response_status == "NO_TOOL_CALL"
                    else "invalid_model_response"
                ),
                "reason": exc.failure_reason or safe_error_message,
                "model_response_text": exc.model_response_text,
            },
            "tool_selected": None,
            "tool_executed": False,
            "report": _report(
                ai_model_called=exc.model_completed,
                ai_request_attempted=exc.request_attempted,
                ai_http_response_received=exc.http_response_received,
                ai_model_completed=exc.model_completed,
                tool_executed=False,
                database_updated=False,
                excel_updated=False,
                email_sent=False,
                final_verification="AI_FAILED",
            ),
        }
        response["ai_request_attempted"] = exc.request_attempted
        response["ai_http_response_received"] = exc.http_response_received
        response["ai_model_completed"] = exc.model_completed
        response["model_error_type"] = type(exc).__name__
        response["model_error_message"] = safe_error_message
        response["model_response_status"] = exc.response_status or "INVALID_RESPONSE"
        response["model_response_text"] = exc.model_response_text
        response["model_response_reason"] = exc.failure_reason or safe_error_message
        if exc.endpoint is not None:
            response["ollama_endpoint"] = exc.endpoint
        if exc.elapsed_seconds is not None:
            response["model_latency_ms"] = round(
                exc.elapsed_seconds * 1000
            )
        return response

    execution.model_name = tool_call.model
    execution.model_called = True
    execution.model_call_status = "called"
    execution.ai_response = tool_call.raw_response
    execution.selected_tool = tool_call.name
    execution.tool_input_json = _json_text(tool_call.arguments)
    session.commit()

    if allowed_tool_names is not None and tool_call.name not in (
        set(allowed_tool_names) | ALWAYS_AVAILABLE_TOOL_NAMES
    ):
        response = (
            "The AI selected an operation that is not allowed for this request; "
            "no tool was executed."
        )
        return _finish_execution(
            session,
            execution,
            response=response,
            result={"error": "tool_not_allowed", "tool": tool_call.name},
            verification_status="TOOL_NOT_ALLOWED",
            model_call=tool_call,
        )

    tool = TOOL_BY_NAME.get(tool_call.name)
    if tool is None:
        response = "The AI selected an unavailable operation; no tool was executed."
        return _finish_execution(
            session,
            execution,
            response=response,
            result={"error": "tool_not_allowed", "tool": tool_call.name},
            verification_status="FAILED",
            model_call=tool_call,
        )

    try:
        arguments = tool_arguments(tool, tool_call.arguments)
    except ValidationError as exc:
        argument_errors = [
            {
                "location": ".".join(str(part) for part in issue["loc"]),
                "type": issue["type"],
                "message": issue["msg"],
            }
            for issue in exc.errors(include_input=False)
        ]
        logger.warning(
            "AI agent rejected arguments for tool %s (%s): %s",
            tool.name,
            type(exc).__name__,
            _json_text(argument_errors),
        )
        response = _clarification_for_validation(exc)
        return _finish_execution(
            session,
            execution,
            response=response,
            result={
                "error": "invalid_tool_arguments",
                "error_type": type(exc).__name__,
                "error_details": argument_errors,
            },
            verification_status="NOT_EXECUTED",
            model_call=tool_call,
        )

    if tool.name in CONFIRMATION_REQUIRED_TOOLS and not confirmed:
        if tool.name == "renew_license":
            context = ToolContext(
                session=session,
                confirmed=False,
                allow_email_send=allow_email_send,
                uploaded_excel=uploaded_excel,
                today=today,
            )
            try:
                renewal_preview = renewal_confirmation_preview(context, arguments)
            except EmployeeManagementError as exc:
                message = str(exc)
                status = (
                    "CLARIFICATION_REQUIRED"
                    if "more than one license matches" in message.casefold()
                    else "NOT_FOUND"
                    if "not found" in message.casefold()
                    else "FAILED"
                )
                return _finish_execution(
                    session,
                    execution,
                    response=message,
                    result={
                        "confirmation_required": False,
                        "error": message,
                    },
                    verification_status=status,
                    model_call=tool_call,
                )
            return _finish_execution(
                session,
                execution,
                response=(
                    f"Please confirm renewal of {renewal_preview['employee_id']} "
                    f"{renewal_preview['license_name']}. Current expiry: "
                    f"{renewal_preview['current_end_date']}. Proposed expiry: "
                    f"{renewal_preview['proposed_end_date']}. No changes have "
                    "been made."
                ),
                result={
                    "confirmation_required": True,
                    "tool": tool.name,
                    "confirmation_preview": renewal_preview,
                    "changes_committed": False,
                },
                verification_status="AWAITING_CONFIRMATION",
                model_call=tool_call,
            )
        response = (
            "Confirmation is required before this operation can change employee "
            "data, renew a license, or send an email."
        )
        return _finish_execution(
            session,
            execution,
            response=response,
            result={
                "confirmation_required": True,
                "tool": tool.name,
                "arguments": tool_call.arguments,
            },
            verification_status="AWAITING_CONFIRMATION",
            model_call=tool_call,
        )
    if tool.name == "send_manager_email" and not allow_email_send:
        return _finish_execution(
            session,
            execution,
            response=(
                "Email delivery requires the separate allow_email_send approval; "
                "no message was sent."
            ),
            result={
                "confirmation_required": True,
                "tool": tool.name,
                "email_delivery_approval_required": True,
            },
            verification_status="AWAITING_CONFIRMATION",
            model_call=tool_call,
        )

    context = ToolContext(
        session=session,
        confirmed=confirmed,
        allow_email_send=allow_email_send,
        uploaded_excel=uploaded_excel,
        today=today,
    )
    try:
        outcome: ToolOutcome = execute_tool(tool, context, arguments)
    except (
        AIServiceError,
        EmployeeManagementError,
        ExcelUploadError,
        EmailDeliveryError,
        NotificationServiceError,
        SQLAlchemyError,
        OSError,
        ValueError,
    ) as exc:
        session.rollback()
        logger.error(
            "AI agent tool %s failed (%s).",
            tool.name,
            type(exc).__name__,
        )
        if isinstance(exc, DuplicateEmployeeLicenseError):
            return _finish_execution(
                session,
                execution,
                response=f"Duplicate prevented: {exc}",
                result={
                    "duplicate": True,
                    "changed": False,
                    "message": str(exc),
                },
                verification_status="DUPLICATE_REJECTED",
                tool_executed=True,
                model_call=tool_call,
            )
        if isinstance(exc, ExcelUploadError) and any(
            phrase in exc.message.casefold()
            for phrase in ("ambiguous", "missing required columns", "no worksheet")
        ):
            return _finish_execution(
                session,
                execution,
                response=f"Please clarify the Excel column mapping: {exc.message}",
                result={
                    "clarification_required": True,
                    "message": exc.message,
                },
                verification_status="CLARIFICATION_REQUIRED",
                tool_executed=True,
                model_call=tool_call,
            )
        if isinstance(
            exc,
            (
                AIServiceError,
                EmployeeManagementError,
                ExcelUploadError,
                EmailDeliveryError,
                NotificationServiceError,
            ),
        ):
            safe_message = str(exc)
        else:
            safe_message = (
                "The operation failed. See server logs for the failure category."
            )
        return _finish_execution(
            session,
            execution,
            response=f"Tool '{tool.name}' failed: {safe_message}",
            result={
                "tool": tool.name,
                "error_type": type(exc).__name__,
                "error": safe_message,
            },
            database_changes="unknown",
            master_excel_changes="unknown",
            email_result="unknown" if tool.name == "send_manager_email" else "not_requested",
            verification_status="FAILED",
            tool_executed=True,
            model_call=tool_call,
        )
    except Exception as exc:
        session.rollback()
        logger.error(
            "Unexpected AI agent tool failure for %s (%s).",
            tool.name,
            type(exc).__name__,
        )
        return _finish_execution(
            session,
            execution,
            response=f"Tool '{tool.name}' failed unexpectedly.",
            result={"tool": tool.name, "error_type": type(exc).__name__},
            verification_status="FAILED",
            tool_executed=True,
            model_call=tool_call,
        )

    return _finish_execution(
        session,
        execution,
        response=f"Executed {tool.name}; verification status: {outcome.verification_status}.",
        result=outcome.result,
        database_changes=outcome.database_changes,
        master_excel_changes=outcome.master_excel_changes,
        email_result=outcome.email_result,
        verification_status=outcome.verification_status,
        tool_executed=True,
        model_call=tool_call,
    )
