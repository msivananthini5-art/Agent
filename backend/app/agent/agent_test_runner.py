"""Isolated, auditable end-to-end scenarios for the configured AI agent."""

from contextlib import contextmanager
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
import hashlib
import json
import logging
import os
from pathlib import Path
import tempfile
import time
from typing import Any, Iterator
from urllib.parse import urlsplit
from uuid import UUID, uuid4

from openpyxl import Workbook, load_workbook
import httpx2
from sqlalchemy import URL, create_engine, func, select
from sqlalchemy.engine import Engine
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy import event
from unittest.mock import MagicMock, patch

from app.agent.employee_agent import run_employee_agent
from app.agent.employee_tools import (
    TOOL_BY_NAME,
    ToolContext,
    UploadedExcel,
    execute_tool,
    tool_arguments,
)
from app.config import settings
from app.database.db import BACKEND_DIR, init_db
from app.database.models import (
    AgentExecution,
    AlertHistory,
    EmailAudit,
    Employee,
    ImportHistory,
    License,
    RenewalHistory,
    utc_now,
)
from app.services.employee_management_service import (
    EmployeeManagementError,
    get_employee,
)
from app.services.excel_service import (
    ExcelUploadError,
    preview_license_workbook_mapping,
)
from app.services.master_excel_service import export_master_workbook


logger = logging.getLogger(__name__)
TEST_RUNS_DIR = BACKEND_DIR / "data" / "ai_agent_test_runs"
TEST_AS_OF = date(2026, 11, 30)
TEST_CASES = (
    {
        "id": "test1",
        "title": "AI Employee Addition",
        "description": "Add EMP5001 with a Microsoft 365 license.",
    },
    {
        "id": "test2",
        "title": "Duplicate Detection",
        "description": "Repeat Test 1 and prove the existing row is unchanged.",
    },
    {
        "id": "test3",
        "title": "Excel Upload and Mapping",
        "description": "Preview AI column mapping and validate before importing.",
    },
    {
        "id": "test4",
        "title": "License Renewal",
        "description": "Renew EMP5001 and verify expiry history and workbook.",
    },
    {
        "id": "test5",
        "title": "Monthly Prediction",
        "description": "Count known SQLite expiries for December through February.",
    },
    {
        "id": "test6",
        "title": "AI Email Generation",
        "description": "Generate a real-model draft and exercise delivery with mock SMTP.",
    },
    {
        "id": "test7",
        "title": "Complete Agent Workflow",
        "description": "Read, forecast, and prepare a draft in verified tool order.",
    },
)


@dataclass(frozen=True)
class TestRunContext:
    run_id: str
    directory: Path
    database_path: Path
    workbook_path: Path
    engine: Engine
    session_factory: sessionmaker[Session]


def _now() -> str:
    return utc_now().isoformat()


def _report_path(directory: Path) -> Path:
    return directory / "execution-report.json"


def _save_report(report: dict[str, Any]) -> None:
    path = _report_path(Path(report["directory"]))
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(".tmp")
    temporary.write_text(
        json.dumps(report, indent=2, ensure_ascii=False, default=str),
        encoding="utf-8",
    )
    os.replace(temporary, path)


def _read_report(directory: Path) -> dict[str, Any]:
    path = _report_path(directory)
    return json.loads(path.read_text(encoding="utf-8"))


def _run_directory(run_id: str) -> Path:
    try:
        normalized_id = str(UUID(run_id))
    except (ValueError, TypeError, AttributeError) as exc:
        raise ValueError("The test run ID is invalid.") from exc
    directory = (TEST_RUNS_DIR / normalized_id).resolve()
    if directory.parent != TEST_RUNS_DIR.resolve():
        raise ValueError("The test run ID is invalid.")
    if not directory.is_dir():
        raise FileNotFoundError("The isolated test run was not found.")
    return directory


def _create_engine(database_path: Path) -> Engine:
    engine = create_engine(
        URL.create("sqlite", database=str(database_path)),
        connect_args={"check_same_thread": False},
        pool_pre_ping=True,
    )

    @event.listens_for(engine, "connect")
    def enable_foreign_keys(connection: Any, _: Any) -> None:
        cursor = connection.cursor()
        try:
            cursor.execute("PRAGMA foreign_keys=ON")
            cursor.execute("PRAGMA busy_timeout=5000")
        finally:
            cursor.close()

    return engine


@contextmanager
def _open_run(run_id: str) -> Iterator[TestRunContext]:
    directory = _run_directory(run_id)
    database_path = directory / "licenseiq_test.sqlite"
    workbook_path = directory / "LicenseIQ_Test_Master.xlsx"
    engine = _create_engine(database_path)
    init_db(engine)
    factory = sessionmaker(
        bind=engine,
        autoflush=False,
        expire_on_commit=False,
        info={"master_workbook_path": str(workbook_path)},
    )
    try:
        yield TestRunContext(
            run_id=run_id,
            directory=directory,
            database_path=database_path,
            workbook_path=workbook_path,
            engine=engine,
            session_factory=factory,
        )
    finally:
        engine.dispose()


def _excel_content(
    rows: list[list[object]],
    *,
    headers: tuple[str, ...] = (
        "Staff Code",
        "Employee",
        "Team",
        "Certificate",
        "Valid From",
        "Valid Until",
    ),
) -> bytes:
    workbook = Workbook()
    worksheet = workbook.active
    worksheet.title = "Employee Upload"
    worksheet.append(headers)
    for row in rows:
        worksheet.append(row)
    from io import BytesIO

    output = BytesIO()
    workbook.save(output)
    workbook.close()
    return output.getvalue()


def _write_test_workbooks(directory: Path) -> None:
    valid = _excel_content(
        [[
            "EMP5002",
            "Priya",
            "HR",
            "Power BI",
            date(2026, 12, 1),
            date(2026, 12, 31),
        ]]
    )
    invalid_date = _excel_content(
        [["EMP5998", "Invalid Date", "HR", "Power BI", "2026-12-01", "31-13-2026"]]
    )
    missing_name = _excel_content(
        [["EMP5999", None, "HR", "Power BI", date(2026, 12, 1), date(2026, 12, 31)]]
    )
    for filename, content in (
        ("valid-alias-upload.xlsx", valid),
        ("invalid-date-upload.xlsx", invalid_date),
        ("missing-field-upload.xlsx", missing_name),
    ):
        (directory / filename).write_bytes(content)


def _seed_test_database(context: TestRunContext) -> None:
    fixtures = (
        ("EMP5003", "January Fixture", "IT", "Visio", date(2027, 1, 15)),
        ("EMP5004", "February Fixture", "IT", "Zoom", date(2027, 2, 15)),
        (
            "EMP5005",
            "Due Today Fixture",
            "Operations",
            "Project Tool",
            TEST_AS_OF + timedelta(days=30),
        ),
    )
    with context.session_factory() as session:
        for employee_id, employee_name, department, license_name, end_date in fixtures:
            session.add(
                Employee(
                    employee_id=employee_id,
                    employee_name=employee_name,
                    department=department,
                )
            )
            session.add(
                License(
                    employee_id=employee_id,
                    employee_name=employee_name,
                    license_name=license_name,
                    license_key=license_name,
                    start_date=date(2026, 1, 1),
                    end_date=end_date,
                )
            )
        session.commit()
        export_master_workbook(session)


def start_test_run() -> dict[str, Any]:
    TEST_RUNS_DIR.mkdir(parents=True, exist_ok=True)
    run_id = str(uuid4())
    directory = TEST_RUNS_DIR / run_id
    directory.mkdir()
    _write_test_workbooks(directory)
    with _open_run(run_id) as context:
        _seed_test_database(context)

    report: dict[str, Any] = {
        "run_id": run_id,
        "directory": str(directory),
        "started_at": _now(),
        "finished_at": None,
        "configured_model_name": settings.OLLAMA_MODEL,
        "test_clock": TEST_AS_OF.isoformat(),
        "test_database": "licenseiq_test.sqlite",
        "test_master_excel": "LicenseIQ_Test_Master.xlsx",
        "notice": (
            "All employee data, workbook changes, alert cycles, and email audit "
            "records are isolated to this test run. SMTP is mocked for email tests."
        ),
        "tests": {
            case["id"]: {
                **case,
                "status": "NOT_RUN",
                "ai_model_called": "NO",
                "ai_request_attempted": "NO",
                "ai_http_response_received": "NO",
                "ai_model_completed": "NO",
                "actual_model_name": None,
                "model_latency_ms": None,
                "model_endpoint": None,
                "model_error_type": None,
                "model_error_message": None,
                "model_response_text": None,
                "model_response_reason": None,
                "model_request_status": "NOT_STARTED",
                "model_completion_status": "NOT_REQUESTED",
                "model_response_status": "NOT_RECEIVED",
                "tool_selected": None,
                "ai_selected_tool": None,
                "tool_selection_source": None,
                "tool_executed": "NO",
                "tool_execution_status": "NOT_RUN",
                "tool_execution_reason": "No tool execution has been attempted.",
                "sqlite_verification": "NOT_CHECKED",
                "sqlite_verification_reason": "SQLite read-back has not been attempted.",
                "master_excel_verification": "NOT_CHECKED",
                "master_excel_verification_reason": (
                    "Master Excel read-back has not been attempted."
                ),
                "final_result": "PENDING",
                "logs": [],
                "model_calls": [],
                "executions": [],
                "mapping_preview": None,
            }
            for case in TEST_CASES
        },
    }
    _save_report(report)
    (TEST_RUNS_DIR / "latest-run-id").write_text(run_id, encoding="ascii")
    return _public_report(report)


def _public_report(report: dict[str, Any]) -> dict[str, Any]:
    result = dict(report)
    result.pop("directory", None)
    return result


def get_latest_test_run() -> dict[str, Any] | None:
    latest_path = TEST_RUNS_DIR / "latest-run-id"
    if not latest_path.is_file():
        return None
    run_id = latest_path.read_text(encoding="ascii").strip()
    return get_test_run(run_id)


def get_test_run(run_id: str) -> dict[str, Any]:
    directory = _run_directory(run_id)
    return _public_report(_read_report(directory))


def _log(case: dict[str, Any], event_type: str, message: str, **details: Any) -> None:
    case["logs"].append(
        {
            "timestamp": _now(),
            "event": event_type,
            "message": message,
            **details,
        }
    )


def _call_real_model(
    context: TestRunContext,
    case: dict[str, Any],
    user_input: str,
    *,
    uploaded_excel: UploadedExcel | None = None,
    confirmed: bool = False,
    allow_email_send: bool = False,
    allowed_tool_names: tuple[str, ...] | None = None,
    orchestration_source: str = "USER_REQUEST",
) -> dict[str, Any]:
    captured_calls: list[dict[str, Any]] = []
    real_post = httpx2.post

    def record_real_request(url: str, **kwargs: Any) -> httpx2.Response:
        request_payload = kwargs.get("json")
        parsed_url = urlsplit(str(url))
        safe_endpoint = (
            f"{parsed_url.scheme}://{parsed_url.hostname}"
            + (f":{parsed_url.port}" if parsed_url.port else "")
            + parsed_url.path
        )
        call: dict[str, Any] = {
            "timestamp": _now(),
            "request_attempted": True,
            "request_status": "IN_FLIGHT",
            "request_payload": request_payload,
            "endpoint": safe_endpoint,
            "model_requested": (
                request_payload.get("model")
                if isinstance(request_payload, dict)
                else None
            ),
            "thinking_enabled": (
                request_payload.get("think")
                if isinstance(request_payload, dict)
                else None
            ),
            "request_kind": (
                "TOOL_SELECTION"
                if isinstance(request_payload, dict)
                and isinstance(request_payload.get("tools"), list)
                else "CONTENT_GENERATION"
            ),
            "tool_schema_names": (
                [
                    schema["function"]["name"]
                    for schema in request_payload["tools"]
                    if isinstance(schema, dict)
                    and isinstance(schema.get("function"), dict)
                    and isinstance(schema["function"].get("name"), str)
                ]
                if isinstance(request_payload, dict)
                and isinstance(request_payload.get("tools"), list)
                else []
            ),
            "response_status": "NOT_RECEIVED",
            "model_response_text": None,
            "http_response_received": False,
            "model_completed": False,
            "actual_model_name": None,
            "http_status": None,
        }
        captured_calls.append(call)
        started = time.monotonic()
        try:
            response = real_post(url, **kwargs)
        except httpx2.ReadTimeout as exc:
            call["latency_ms"] = round((time.monotonic() - started) * 1000)
            call["request_status"] = "FAILED"
            call["response_status"] = "READ_TIMEOUT"
            call["error_type"] = type(exc).__name__
            call["error_message"] = (
                "Ollama did not return data before the configured read timeout."
            )
            call["http_response_received"] = False
            raise
        except httpx2.TimeoutException as exc:
            call["latency_ms"] = round((time.monotonic() - started) * 1000)
            call["request_status"] = "FAILED"
            call["response_status"] = "NO_HTTP_RESPONSE"
            call["error_type"] = type(exc).__name__
            call["error_message"] = (
                "Ollama request timed out before receiving an HTTP response."
            )
            raise
        except httpx2.RequestError as exc:
            call["latency_ms"] = round((time.monotonic() - started) * 1000)
            call["request_status"] = "FAILED"
            call["response_status"] = "NO_HTTP_RESPONSE"
            call["error_type"] = type(exc).__name__
            call["error_message"] = "Ollama HTTP request failed before a response."
            raise
        call["latency_ms"] = round((time.monotonic() - started) * 1000)
        call["http_response_received"] = True
        call["request_status"] = (
            "HTTP_SUCCESS" if 200 <= response.status_code < 300 else "HTTP_ERROR"
        )
        call["http_status"] = response.status_code
        call["response_body"] = response.text[:20_000]
        try:
            response_json = response.json()
        except (ValueError, httpx2.RequestError):
            call["response_status"] = "INVALID_JSON"
        else:
            call["response_status"] = "JSON_RECEIVED"
            if isinstance(response_json, dict):
                actual_model = response_json.get("model")
                if isinstance(actual_model, str) and actual_model:
                    call["actual_model_name"] = actual_model
                call["model_completed"] = (
                    response.status_code < 300
                    and response_json.get("done") is True
                )
                call["model_completion_status"] = (
                    "MODEL_COMPLETED"
                    if call["model_completed"]
                    else "MODEL_INCOMPLETE"
                )
                message = response_json.get("message")
                if isinstance(message, dict):
                    response_text = message.get("content")
                    if isinstance(response_text, str) and response_text.strip():
                        call["model_response_text"] = response_text
                    if (
                        call["model_completed"]
                        and response_text
                        and not message.get("tool_calls")
                        and call["request_kind"] == "TOOL_SELECTION"
                    ):
                        call["response_status"] = "NO_TOOL_CALL"
                    elif (
                        call["model_completed"]
                        and call["request_kind"] == "CONTENT_GENERATION"
                    ):
                        call["response_status"] = "CONTENT_RECEIVED"
                    if (
                        call["request_kind"] == "TOOL_SELECTION"
                        and isinstance(message.get("tool_calls"), list)
                        and len(message["tool_calls"]) > 1
                    ):
                        call["response_status"] = "MULTIPLE_TOOL_CALLS"
                        call["error_type"] = "AIInvalidResponseError"
                        call["error_message"] = (
                            f"The model returned {len(message['tool_calls'])} tool "
                            "calls; only one validated tool call is accepted per request."
                        )
        return response

    with patch(
        "app.ai.ollama_client.httpx2.post",
        side_effect=record_real_request,
    ):
        with context.session_factory() as session:
            result = run_employee_agent(
                session,
                user_input,
                confirmed=confirmed,
                allow_email_send=allow_email_send,
                uploaded_excel=uploaded_excel,
                today=TEST_AS_OF,
                allowed_tool_names=allowed_tool_names,
            )

    if captured_calls and result.get("model_response_status") in {
        "NO_TOOL_CALL",
        "MULTIPLE_TOOL_CALLS",
        "INVALID_TOOL_CALL",
    }:
        selection_calls = [
            call for call in captured_calls if call["request_kind"] == "TOOL_SELECTION"
        ]
        if selection_calls:
            selection_calls[-1]["response_status"] = result["model_response_status"]
            selection_calls[-1]["error_type"] = result.get("model_error_type")
            selection_calls[-1]["error_message"] = result.get("model_response_reason")
    case["model_calls"].extend(captured_calls)
    selection_call = next(
        (
            call
            for call in captured_calls
            if call["request_kind"] == "TOOL_SELECTION"
        ),
        None,
    )
    with context.session_factory() as session:
        execution = session.get(AgentExecution, result["execution_id"])
        if execution is None:
            raise RuntimeError("The AI agent execution audit could not be verified.")
        stored_execution = {
            "id": execution.id,
            "started_at": execution.started_at.isoformat(),
            "finished_at": (
                execution.finished_at.isoformat()
                if execution.finished_at
                else None
            ),
            "user_input": execution.user_input,
            "model_name": execution.model_name,
            "model_called": execution.model_called,
            "model_call_status": execution.model_call_status,
            "ai_response": execution.ai_response,
            "selected_tool": execution.selected_tool,
            "selection_source": (
                "AI model response" if execution.selected_tool else None
            ),
            "orchestration_source": orchestration_source,
            "tool_schema_names": (
                selection_call.get("tool_schema_names")
                if selection_call
                else []
            ),
            "tool_input": execution.tool_input_json,
            "tool_execution_result": execution.tool_execution_result,
            "database_changes": execution.database_changes,
            "master_excel_changes": execution.master_excel_changes,
            "email_result": execution.email_result,
            "verification_status": execution.verification_status,
        }
    case["executions"].append(stored_execution)
    _log(
        case,
        "agent_execution",
        f"Agent execution {execution.id} completed.",
        execution_id=execution.id,
        tool=execution.selected_tool,
        verification_status=execution.verification_status,
    )
    _save_report(_read_report(context.directory))
    return result


def _refresh_model_observations(case: dict[str, Any]) -> None:
    calls = case["model_calls"]
    executions = case["executions"]
    selection_calls = [
        call
        for call in calls
        if call.get("request_kind", "TOOL_SELECTION") == "TOOL_SELECTION"
    ]
    model_executions = [
        execution for execution in executions if execution.get("model_called")
    ]
    successful_http = [
        call
        for call in calls
        if isinstance(call.get("http_status"), int)
        and 200 <= call["http_status"] < 300
    ]
    case["ai_request_attempted"] = "YES" if calls else "NO"
    case["ai_http_response_received"] = (
        "YES" if any(call.get("http_response_received") for call in calls) else "NO"
    )
    completed_calls = [
        call for call in calls if call.get("model_completed") is True
    ]
    case["ai_model_completed"] = (
        "YES" if calls and len(completed_calls) == len(calls) else "NO"
    )
    case["ai_model_called"] = case["ai_model_completed"]
    model_names = [
        call["actual_model_name"]
        for call in successful_http
        if call.get("actual_model_name")
    ]
    case["actual_model_name"] = (
        model_names[0] if model_names else None
    )
    expected_model = settings.OLLAMA_MODEL
    case["model_name_verified"] = bool(calls) and all(
        call.get("model_requested") == expected_model
        and call.get("actual_model_name") == expected_model
        for call in calls
    )
    case["model_latency_ms"] = (
        sum(int(call.get("latency_ms", 0)) for call in calls)
        if calls
        else None
    )
    case["model_endpoint"] = calls[-1].get("endpoint") if calls else None
    failed_call = next(
        (call for call in reversed(calls) if call.get("error_type")),
        None,
    )
    case["model_error_type"] = (
        failed_call.get("error_type") if failed_call else None
    )
    case["model_error_message"] = (
        failed_call.get("error_message") if failed_call else None
    )
    last_selection_call = selection_calls[-1] if selection_calls else None
    case["model_response_text"] = (
        last_selection_call.get("model_response_text")
        if last_selection_call
        else None
    )
    case["model_response_reason"] = (
        last_selection_call.get("error_message")
        if last_selection_call
        and last_selection_call.get("response_status")
        in {"NO_TOOL_CALL", "MULTIPLE_TOOL_CALLS", "INVALID_TOOL_CALL"}
        else None
    )
    case["model_request_status"] = (
        "READ_TIMEOUT"
        if any(call.get("response_status") == "READ_TIMEOUT" for call in calls)
        else "HTTP_SUCCESS"
        if calls and len(successful_http) == len(calls)
        else "FAILED"
        if calls
        else "NOT_SENT"
    )
    case["model_completion_status"] = (
        "MODEL_COMPLETED"
        if calls and len(completed_calls) == len(calls)
        else "MODEL_INCOMPLETE"
        if calls
        else "NOT_REQUESTED"
    )
    selection_statuses = {
        call.get("response_status") for call in selection_calls
    }
    case["model_response_status"] = (
        "MULTIPLE_TOOL_CALLS"
        if "MULTIPLE_TOOL_CALLS" in selection_statuses
        else "NO_TOOL_CALL"
        if "NO_TOOL_CALL" in selection_statuses
        else "INVALID_TOOL_CALL"
        if "INVALID_TOOL_CALL" in selection_statuses
        else "VALID"
        if model_executions
        and all(
            execution.get("selected_tool") for execution in model_executions
        )
        and selection_calls
        and all(call.get("model_completed") for call in selection_calls)
        else "INVALID_OR_INCOMPLETE"
        if any(call.get("http_response_received") for call in selection_calls)
        else "NO_HTTP_RESPONSE"
        if selection_calls
        else "NOT_RECEIVED"
    )
    case["tool_executed"] = (
        "YES"
        if any(
            execution.get("selected_tool")
            and execution.get("verification_status")
            not in {"NOT_EXECUTED", "AWAITING_CONFIRMATION"}
            for execution in executions
        )
        else "NO"
    )
    case["tool_selected"] = (
        executions[-1]["selected_tool"] if executions else None
    )
    case["ai_selected_tool"] = (
        model_executions[-1].get("selected_tool") if model_executions else None
    )
    case["tool_selection_source"] = (
        executions[-1].get("selection_source") if executions else None
    )


def _employee_snapshot(session: Session, employee_id: str) -> dict[str, Any] | None:
    return get_employee(session, employee_id)


def _license_count(session: Session) -> int:
    return int(session.scalar(select(func.count()).select_from(License)) or 0)


def _workbook_rows(workbook_path: Path) -> list[dict[str, Any]]:
    workbook = load_workbook(workbook_path, read_only=True, data_only=True)
    try:
        sheet = workbook["Master"]
        rows = sheet.iter_rows(values_only=True)
        headers = next(rows, ())
        return [
            dict(zip(headers, row, strict=False))
            for row in rows
            if any(value is not None for value in row)
        ]
    finally:
        workbook.close()


def _excel_date(value: Any) -> date | None:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    if isinstance(value, str):
        try:
            return date.fromisoformat(value)
        except ValueError:
            return None
    return None


def _master_contains(
    workbook_path: Path,
    *,
    employee_id: str,
    license_name: str,
    employee_name: str | None = None,
    start_date: date | None = None,
    end_date: date | None = None,
) -> bool:
    for row in _workbook_rows(workbook_path):
        stored_end_date = row.get("End Date")
        stored_start_date = row.get("Start Date")
        if hasattr(stored_end_date, "date"):
            stored_end_date = stored_end_date.date()
        elif isinstance(stored_end_date, str):
            try:
                stored_end_date = date.fromisoformat(stored_end_date)
            except ValueError:
                continue
        if hasattr(stored_start_date, "date"):
            stored_start_date = stored_start_date.date()
        elif isinstance(stored_start_date, str):
            try:
                stored_start_date = date.fromisoformat(stored_start_date)
            except ValueError:
                continue
        if (
            row.get("Employee ID") == employee_id
            and row.get("License Name") == license_name
            and (employee_name is None or row.get("Employee Name") == employee_name)
            and (start_date is None or stored_start_date == start_date)
            and (end_date is None or stored_end_date == end_date)
        ):
            return True
    return False


def _set_final(
    report: dict[str, Any],
    case: dict[str, Any],
    *,
    passed: bool,
    tool_status: str,
    tool_reason: str | None = None,
    sqlite_status: str,
    sqlite_reason: str | None = None,
    excel_status: str,
    excel_reason: str | None = None,
) -> dict[str, Any]:
    _refresh_model_observations(case)
    passed = passed and case.get("model_name_verified") is True
    if not passed and tool_status == "SUCCESS" and not case.get("model_name_verified"):
        tool_status = "MODEL IDENTITY UNVERIFIED"
    case["tool_execution_status"] = tool_status
    case["tool_execution_reason"] = tool_reason or {
        "SUCCESS": "The selected tool completed successfully.",
        "FAILED": "The selected tool did not complete successfully.",
        "MODEL IDENTITY UNVERIFIED": (
            "The configured model identity could not be verified."
        ),
    }.get(tool_status, f"Tool execution status: {tool_status}.")
    case["sqlite_verification"] = sqlite_status
    case["sqlite_verification_reason"] = sqlite_reason or {
        "VERIFIED": "Independent SQLite read-back matched the expected result.",
        "FAILED": "Independent SQLite read-back did not match the expected result.",
        "NOT VERIFIED": "Independent SQLite read-back could not be completed.",
    }.get(sqlite_status, f"SQLite verification status: {sqlite_status}.")
    case["master_excel_verification"] = excel_status
    case["master_excel_verification_reason"] = excel_reason or {
        "VERIFIED": (
            "Independent Master Excel read-back matched the expected result."
        ),
        "FAILED": (
            "Independent Master Excel read-back did not match the expected result."
        ),
        "NOT VERIFIED": (
            "Independent Master Excel read-back could not be completed."
        ),
    }.get(excel_status, f"Master Excel verification status: {excel_status}.")
    case["final_result"] = "PASS" if passed else "FAIL"
    case["status"] = case["final_result"]
    case["finished_at"] = _now()
    _log(
        case,
        "final_verification",
        f"Final result: {case['final_result']}.",
        sqlite=sqlite_status,
        master_excel=excel_status,
    )
    _save_report(report)
    return _public_report(report)


def _require_case(report: dict[str, Any], test_id: str) -> dict[str, Any]:
    case = report["tests"].get(test_id)
    if case is None:
        raise ValueError("The requested test case does not exist.")
    return case


def preview_excel_test(run_id: str) -> dict[str, Any]:
    directory = _run_directory(run_id)
    report = _read_report(directory)
    case = _require_case(report, "test3")
    if case["status"] == "RUNNING":
        raise ValueError("Test 3 is already running.")
    case["status"] = "RUNNING"
    case["started_at"] = _now()
    case["model_calls"] = []
    case["executions"] = []
    case["logs"] = []
    case["final_result"] = "PENDING"
    case["mapping_preview"] = None
    _save_report(report)

    with _open_run(run_id) as context:
        with context.session_factory() as session:
            initial_license_count = _license_count(session)
        initial_workbook_hash = hashlib.sha256(
            context.workbook_path.read_bytes()
        ).hexdigest()

        valid_content = (directory / "valid-alias-upload.xlsx").read_bytes()
        valid_upload = UploadedExcel("valid-alias-upload.xlsx", valid_content)
        valid_result = _call_real_model(
            context,
            case,
            (
                "Preview the attached workbook's column mapping. Use the supplied "
                "worksheet and header metadata to infer the employee ID, employee "
                "name, license identity, start date, and end date columns. Include "
                "exact source header names and every required tool argument. Set "
                "license_identity_type to license_name for a product or license "
                "title, or license_key for an identifier. Then validate every row. "
                "Do not import."
            ),
            uploaded_excel=valid_upload,
            allowed_tool_names=("preview_employee_excel_mapping",),
        )
        raw_valid_preview = valid_result.get("result")
        valid_preview = (
            raw_valid_preview if isinstance(raw_valid_preview, dict) else {}
        )

        invalid_previews: list[dict[str, Any]] = []
        for filename, prompt in (
            (
                "invalid-date-upload.xlsx",
                "Preview the attached workbook's column mapping. Infer employee "
                "identity, license identity, and date columns from its headers, "
                "include every required tool argument, set license_identity_type "
                "to license_name for a product/license title or license_key for "
                "an identifier, then validate every row. Do not import.",
            ),
            (
                "missing-field-upload.xlsx",
                "Preview the attached workbook's column mapping. Infer employee "
                "identity, license identity, and date columns from its headers, "
                "include every required tool argument, set license_identity_type "
                "to license_name for a product/license title or license_key for "
                "an identifier, then validate every row. Do not import.",
            ),
        ):
            content = (directory / filename).read_bytes()
            result = _call_real_model(
                context,
                case,
                prompt,
                uploaded_excel=UploadedExcel(filename, content),
                allowed_tool_names=("preview_employee_excel_mapping",),
            )
            invalid_preview = result.get("result")
            invalid_previews.append(
                invalid_preview if isinstance(invalid_preview, dict) else {}
            )

        with context.session_factory() as session:
            unchanged_license_count = _license_count(session)
            invalid_employee_ids = {
                employee_id
                for employee_id in ("EMP5998", "EMP5999")
                if session.get(Employee, employee_id) is not None
            }
        unchanged_workbook_hash = hashlib.sha256(
            context.workbook_path.read_bytes()
        ).hexdigest()

    actual_mapping = (valid_preview or {}).get("mapping", [])
    invalid_date_errors = (
        invalid_previews[0].get("row_errors", [])
        if invalid_previews
        else []
    )
    missing_field_errors = (
        invalid_previews[1].get("row_errors", [])
        if len(invalid_previews) > 1
        else []
    )
    invalid_date_explained = any(
        "End Date" in message
        for issue in invalid_date_errors
        for message in issue.get("messages", [])
    )
    missing_field_explained = any(
        "Employee Name" in message
        for issue in missing_field_errors
        for message in issue.get("messages", [])
    )
    invalid_blocked = (
        len(invalid_previews) == 2
        and all(preview.get("valid") is False for preview in invalid_previews)
        and all(preview.get("invalid_rows", 0) > 0 for preview in invalid_previews)
        and invalid_date_explained
        and missing_field_explained
    )
    preview_tools_verified = (
        len(case["executions"]) == 3
        and all(
            execution.get("selected_tool") == "preview_employee_excel_mapping"
            and execution.get("model_called") is True
            for execution in case["executions"]
        )
        and case["executions"][0].get("verification_status") == "VERIFIED"
        and all(
            execution.get("verification_status") == "INPUT_INVALID"
            for execution in case["executions"][1:]
        )
    )
    no_write_verified = (
        initial_license_count == unchanged_license_count
        and initial_workbook_hash == unchanged_workbook_hash
        and not invalid_employee_ids
    )
    _refresh_model_observations(case)
    preview_ok = (
        valid_result.get("report", {}).get("AI MODEL CALLED") == "YES"
        and valid_result.get("report", {}).get("TOOL EXECUTED") == "YES"
        and valid_result.get("result", {}).get("valid") is True
        and bool(actual_mapping)
        and not valid_preview.get("unmapped_columns", [])
        and not valid_preview.get("required_fields_missing", [])
        and valid_preview.get("valid_rows", 0) > 0
        and valid_preview.get("invalid_rows", 0) == 0
        and invalid_blocked
        and preview_tools_verified
        and no_write_verified
        and case.get("model_name_verified") is True
    )
    case["mapping_preview"] = {
        "valid_workbook": valid_preview,
        "invalid_date_workbook": invalid_previews[0] if invalid_previews else None,
        "missing_field_workbook": invalid_previews[1] if len(invalid_previews) > 1 else None,
        "invalid_uploads_blocked": invalid_blocked,
        "invalid_date_explained": invalid_date_explained,
        "missing_field_explained": missing_field_explained,
        "preview_tools_verified": preview_tools_verified,
        "database_and_workbook_unchanged": no_write_verified,
    }
    case["tool_execution_status"] = (
        "PREVIEW_SUCCESS; INVALID FILES BLOCKED"
        if preview_ok
        else "PREVIEW FAILED"
    )
    case["tool_execution_reason"] = (
        "AI mapping preview completed; deliberately invalid workbooks were blocked. "
        "Import still requires explicit user confirmation."
        if preview_ok
        else "The AI preview or one of the invalid-workbook checks failed."
    )
    case["sqlite_verification"] = (
        "VERIFIED" if no_write_verified else "FAILED"
    )
    case["sqlite_verification_reason"] = (
        "Fresh isolated SQLite read-back confirmed preview made no database changes."
        if no_write_verified
        else "SQLite records changed during preview; preview must not write."
    )
    case["master_excel_verification"] = (
        "VERIFIED" if no_write_verified else "FAILED"
    )
    case["master_excel_verification_reason"] = (
        "Independent isolated Master Excel read-back confirmed preview made no "
        "workbook changes."
        if no_write_verified
        else "Master Excel changed during preview; preview must not write."
    )
    case["status"] = "AWAITING_IMPORT" if preview_ok else "FAIL"
    case["final_result"] = "PENDING" if preview_ok else "FAIL"
    case["previewed_at"] = _now()
    _log(
        case,
        "mapping_preview",
        "AI-proposed mapping and invalid workbook validations completed without importing.",
        valid_mapping=actual_mapping,
        invalid_uploads_blocked=invalid_blocked,
        database_and_workbook_unchanged=no_write_verified,
    )
    _save_report(report)
    return _public_report(report)


def _execute_confirmed_import_tool(
    context: TestRunContext,
    case: dict[str, Any],
    upload: UploadedExcel,
) -> dict[str, Any]:
    tool = TOOL_BY_NAME["import_employee_excel"]
    with context.session_factory() as session:
        execution = AgentExecution(
            user_input=(
                "Import the validated workbook after explicit preview confirmation."
            ),
            model_name=settings.OLLAMA_MODEL,
            model_called=False,
            model_call_status="NOT_REQUESTED",
            ai_response=(
                "No model request: the import tool was dispatched after explicit "
                "preview confirmation."
            ),
            selected_tool=tool.name,
            tool_input_json="{}",
            verification_status="PENDING",
        )
        session.add(execution)
        session.commit()
        execution_id = execution.id
        try:
            arguments = tool_arguments(tool, {})
            outcome = execute_tool(
                tool,
                ToolContext(
                    session=session,
                    confirmed=True,
                    uploaded_excel=upload,
                    today=TEST_AS_OF,
                ),
                arguments,
            )
        except (
            ExcelUploadError,
            SQLAlchemyError,
            OSError,
            RuntimeError,
            ValueError,
        ) as exc:
            session.rollback()
            logger.exception(
                "Confirmed isolated Excel import failed (%s), run=%s.",
                type(exc).__name__,
                context.run_id,
            )
            execution = session.get(AgentExecution, execution_id)
            if execution is None:
                raise RuntimeError(
                    "The failed Excel import audit could not be recovered."
                ) from exc
            safe_message = (
                exc.message
                if isinstance(exc, ExcelUploadError)
                else "The isolated Excel import failed; see backend logs for details."
            )
            result = {
                "error_type": type(exc).__name__,
                "error_message": safe_message,
            }
            execution.tool_execution_result = json.dumps(result, ensure_ascii=False)
            execution.database_changes = "unknown; independent read-back required"
            execution.master_excel_changes = (
                "unknown; independent read-back required"
            )
            execution.verification_status = "FAILED"
            execution.finished_at = utc_now()
            session.commit()
            tool_result = None
        else:
            result = outcome.result
            execution.tool_execution_result = json.dumps(
                result, ensure_ascii=False, default=str
            )
            execution.database_changes = outcome.database_changes
            execution.master_excel_changes = outcome.master_excel_changes
            execution.verification_status = outcome.verification_status
            execution.finished_at = utc_now()
            session.commit()
            tool_result = result

        stored_execution = {
            "id": execution.id,
            "started_at": execution.started_at.isoformat(),
            "finished_at": execution.finished_at.isoformat(),
            "user_input": execution.user_input,
            "model_name": execution.model_name,
            "model_called": execution.model_called,
            "model_call_status": execution.model_call_status,
            "ai_response": execution.ai_response,
            "selected_tool": execution.selected_tool,
            "selection_source": "EXPLICIT_PREVIEW_CONFIRMATION",
            "tool_input": execution.tool_input_json,
            "tool_execution_result": execution.tool_execution_result,
            "database_changes": execution.database_changes,
            "master_excel_changes": execution.master_excel_changes,
            "email_result": execution.email_result,
            "verification_status": execution.verification_status,
        }
    case["executions"].append(stored_execution)
    _log(
        case,
        "confirmed_import_tool_execution",
        "Dispatched import_employee_excel with empty arguments after explicit "
        "preview confirmation; approved mapping and worksheet were server-side "
        "upload context.",
        execution_id=stored_execution["id"],
        selection_source=stored_execution["selection_source"],
        verification_status=stored_execution["verification_status"],
        error_type=(result or {}).get("error_type"),
        error_message=(result or {}).get("error_message"),
    )
    return {
        "execution_id": stored_execution["id"],
        "result": tool_result,
        "error_type": (result or {}).get("error_type"),
        "error_message": (result or {}).get("error_message"),
    }


def import_excel_test(run_id: str) -> dict[str, Any]:
    directory = _run_directory(run_id)
    report = _read_report(directory)
    case = _require_case(report, "test3")
    preview = case.get("mapping_preview")
    if case["status"] != "AWAITING_IMPORT" or not preview:
        raise ValueError("Run and verify the Excel mapping preview before importing.")
    approved_preview = preview.get("valid_workbook") or {}
    if not approved_preview.get("valid"):
        raise ValueError("The valid workbook preview did not pass validation.")
    case["status"] = "RUNNING"
    case["started_at"] = case.get("started_at") or _now()
    _save_report(report)

    content = (directory / "valid-alias-upload.xlsx").read_bytes()
    field_mapping = approved_preview.get("field_mapping")
    worksheet_name = approved_preview.get("worksheet")
    if not isinstance(field_mapping, dict) or not field_mapping or not worksheet_name:
        revalidation_error = {
            "error_type": "InvalidPreview",
            "error_message": (
                "The approved preview did not contain a usable worksheet mapping."
            ),
        }
    else:
        try:
            revalidated_preview = preview_license_workbook_mapping(
                "valid-alias-upload.xlsx",
                content,
                worksheet_name=worksheet_name,
                field_mapping=field_mapping,
            )
        except (ExcelUploadError, OSError, ValueError) as exc:
            logger.exception(
                "Approved isolated Excel preview could not be revalidated (%s), "
                "run=%s.",
                type(exc).__name__,
                run_id,
            )
            revalidation_error = {
                "error_type": type(exc).__name__,
                "error_message": (
                    exc.message
                    if isinstance(exc, ExcelUploadError)
                    else "The approved workbook could not be revalidated."
                ),
            }
        else:
            revalidation_error = None
            if (
                not revalidated_preview.get("valid")
                or revalidated_preview.get("valid_rows")
                != approved_preview.get("valid_rows")
                or revalidated_preview.get("invalid_rows") != 0
            ):
                revalidation_error = {
                    "error_type": "ApprovedPreviewMismatch",
                    "error_message": (
                        "The workbook no longer matches the approved preview or "
                        "contains rows that are not valid for import."
                    ),
                }

    if revalidation_error is not None:
        _log(
            case,
            "import_blocked",
            "Import was not executed because the approved preview could not be "
            "revalidated; no database or workbook write was attempted.",
            **revalidation_error,
        )
        _refresh_model_observations(case)
        return _set_final(
            report,
            case,
            passed=False,
            tool_status="NOT EXECUTED",
            tool_reason=revalidation_error["error_message"],
            sqlite_status="VERIFIED",
            sqlite_reason=(
                "The importer was not invoked; the preview phase independently "
                "verified the isolated database remained unchanged."
            ),
            excel_status="VERIFIED",
            excel_reason=(
                "The importer was not invoked; the preview phase independently "
                "verified the isolated Master Excel workbook remained unchanged."
            ),
        )

    upload = UploadedExcel(
        "valid-alias-upload.xlsx",
        content,
        field_mapping=field_mapping,
        worksheet_name=worksheet_name,
    )
    with _open_run(run_id) as context:
        result = _execute_confirmed_import_tool(context, case, upload)
        expected_database = context.directory / "licenseiq_test.sqlite"
        sqlite_status = "NOT VERIFIED"
        sqlite_errors: list[str] = []
        employee: dict[str, Any] | None = None
        import_count = 0
        invalid_ids: list[str] = []
        if context.database_path.resolve() != expected_database.resolve():
            sqlite_errors.append(
                "The read-back context did not target this run's licenseiq_test.sqlite."
            )
        else:
            try:
                with context.session_factory() as session:
                    employee = _employee_snapshot(session, "EMP5002")
                    import_count = int(
                        session.scalar(
                            select(func.count()).select_from(ImportHistory)
                        )
                        or 0
                    )
                    employee_count = int(
                        session.scalar(
                            select(func.count()).select_from(Employee).where(
                                Employee.employee_id == "EMP5002"
                            )
                        )
                        or 0
                    )
                    license_count = int(
                        session.scalar(
                            select(func.count()).select_from(License).where(
                                License.employee_id == "EMP5002"
                            )
                        )
                        or 0
                    )
                    invalid_ids = [
                        employee_id
                        for employee_id in ("EMP5998", "EMP5999")
                        if session.get(Employee, employee_id) is not None
                    ]
            except SQLAlchemyError as exc:
                logger.exception(
                    "Isolated Test 3 SQLite verification failed (%s).",
                    type(exc).__name__,
                )
                sqlite_errors.append(
                    f"Independent SQLite read-back raised {type(exc).__name__}; "
                    "see backend logs for the complete error."
                )
            else:
                if employee is None:
                    sqlite_errors.append("EMP5002 was not found in isolated SQLite.")
                else:
                    if employee["employee_name"] != "Priya":
                        sqlite_errors.append(
                            "SQLite employee_name expected 'Priya', got "
                            f"{employee['employee_name']!r}."
                        )
                    if employee["department"] != "HR":
                        sqlite_errors.append(
                            "SQLite department expected 'HR', got "
                            f"{employee['department']!r}."
                        )
                    if len(employee["licenses"]) != 1:
                        sqlite_errors.append(
                            "SQLite expected one EMP5002 license, found "
                            f"{len(employee['licenses'])}."
                        )
                    else:
                        license_record = employee["licenses"][0]
                        for field, expected in (
                            ("license_name", "Power BI"),
                            ("start_date", "2026-12-01"),
                            ("end_date", "2026-12-31"),
                        ):
                            if license_record[field] != expected:
                                sqlite_errors.append(
                                    f"SQLite {field} expected {expected!r}, got "
                                    f"{license_record[field]!r}."
                                )
                if employee_count != 1:
                    sqlite_errors.append(
                        f"Expected one EMP5002 SQLite row, found {employee_count}."
                    )
                if license_count != 1:
                    sqlite_errors.append(
                        f"Expected one EMP5002 license row, found {license_count}."
                    )
                if import_count != 1:
                    sqlite_errors.append(
                        f"Expected one import audit row, found {import_count}."
                    )
                if invalid_ids:
                    sqlite_errors.append(
                        "Invalid fixture employees were imported: "
                        + ", ".join(invalid_ids)
                        + "."
                    )
                sqlite_status = "FAILED" if sqlite_errors else "VERIFIED"

        expected_workbook = context.directory / "LicenseIQ_Test_Master.xlsx"
        excel_status = "NOT VERIFIED"
        excel_errors: list[str] = []
        if context.workbook_path.resolve() != expected_workbook.resolve():
            excel_errors.append(
                "The read-back context did not target this run's isolated Master workbook."
            )
        else:
            try:
                matching_rows = [
                    row
                    for row in _workbook_rows(context.workbook_path)
                    if row.get("Employee ID") == "EMP5002"
                    and row.get("License Name") == "Power BI"
                ]
            except (OSError, KeyError, ValueError) as exc:
                logger.exception(
                    "Isolated Test 3 Master Excel verification failed (%s).",
                    type(exc).__name__,
                )
                excel_errors.append(
                    f"Independent Master Excel read-back raised {type(exc).__name__}; "
                    "see backend logs for the complete error."
                )
            else:
                if len(matching_rows) != 1:
                    excel_errors.append(
                        "Expected one EMP5002 Power BI row in Master Excel, found "
                        f"{len(matching_rows)}."
                    )
                else:
                    row = matching_rows[0]
                    expected_values = {
                        "Employee Name": "Priya",
                        "Start Date": date(2026, 12, 1),
                        "End Date": date(2026, 12, 31),
                    }
                    for field, expected in expected_values.items():
                        actual = (
                            _excel_date(row.get(field))
                            if field in {"Start Date", "End Date"}
                            else row.get(field)
                        )
                        if actual != expected:
                            excel_errors.append(
                                f"Master Excel {field} expected {expected!r}, "
                                f"got {actual!r}."
                            )
                excel_status = "FAILED" if excel_errors else "VERIFIED"

    execution = case["executions"][-1] if case["executions"] else {}
    tool_result = result.get("result") or {}
    tool_ok = (
        execution.get("selected_tool") == "import_employee_excel"
        and execution.get("selection_source") == "EXPLICIT_PREVIEW_CONFIRMATION"
        and execution.get("model_called") is False
        and execution.get("verification_status") == "VERIFIED"
        and tool_result.get("imported") is True
        and tool_result.get("inserted_rows") == 1
    )
    sqlite_ok = sqlite_status == "VERIFIED"
    excel_ok = excel_status == "VERIFIED"
    _refresh_model_observations(case)
    preview_ok = bool(
        preview.get("preview_tools_verified")
        and preview.get("invalid_uploads_blocked")
        and preview.get("database_and_workbook_unchanged")
        and approved_preview.get("valid")
    )
    passed = (
        tool_ok
        and sqlite_ok
        and excel_ok
        and preview_ok
        and case.get("ai_model_completed") == "YES"
        and case.get("model_name_verified") is True
    )
    tool_reason = (
        "The empty-argument import tool executed after explicit preview "
        "confirmation using the approved mapping and worksheet context."
        if tool_ok
        else result.get("error_message")
        or "The import tool did not return one inserted validated row."
    )
    sqlite_reason = (
        "Fresh session verified EMP5002, its Power BI license and dates, exactly "
        "one import record, and no invalid fixture employees in "
        f"{context.database_path}."
        if sqlite_ok
        else "; ".join(sqlite_errors)
    )
    excel_reason = (
        "Independent read-back verified the expected EMP5002 Power BI row, "
        "employee name, start date, and end date in the isolated Master workbook."
        if excel_ok
        else "; ".join(excel_errors)
    )
    _log(
        case,
        "independent_verification",
        "Re-read the imported employee from the isolated SQLite file and Master "
        "workbook after the tool transaction committed.",
        database_path=str(context.database_path),
        workbook_path=str(context.workbook_path),
        sqlite_status=sqlite_status,
        sqlite_reason=sqlite_reason,
        master_excel_status=excel_status,
        master_excel_reason=excel_reason,
        invalid_rows_imported=bool(invalid_ids),
    )
    return _set_final(
        report,
        case,
        passed=passed,
        tool_status="SUCCESS" if tool_ok else "FAILED",
        tool_reason=tool_reason,
        sqlite_status=sqlite_status,
        sqlite_reason=sqlite_reason,
        excel_status=excel_status,
        excel_reason=excel_reason,
    )


def _case1(
    context: TestRunContext,
    report: dict[str, Any],
    case: dict[str, Any],
) -> dict[str, Any]:
    with context.session_factory() as session:
        before = _employee_snapshot(session, "EMP5001")
        initial_license_count = _license_count(session)
    result = _call_real_model(
        context,
        case,
        (
            "Add employee EMP5001, name Arun Kumar, department IT, license "
            "Microsoft 365, start date 2026-12-01, end date 2026-12-31. "
            "Treat these ISO dates literally."
        ),
    )
    sqlite_status = "NOT VERIFIED"
    sqlite_reason = "Independent SQLite read-back has not completed."
    employee_count = employee_license_count = 0
    try:
        with context.session_factory() as session:
            after = _employee_snapshot(session, "EMP5001")
            final_license_count = _license_count(session)
            employee_count = int(
                session.scalar(
                    select(func.count()).select_from(Employee).where(
                        Employee.employee_id == "EMP5001"
                    )
                )
                or 0
            )
            employee_license_count = int(
                session.scalar(
                    select(func.count()).select_from(License).where(
                        License.employee_id == "EMP5001",
                        License.license_key == "microsoft 365",
                    )
                )
                or 0
            )
        sqlite_errors: list[str] = []
        if before is not None:
            sqlite_errors.append("EMP5001 already existed before the test.")
        if after is None:
            sqlite_errors.append("EMP5001 was not found after the tool execution.")
        else:
            if after["employee_name"] != "Arun Kumar":
                sqlite_errors.append(
                    f"employee_name expected 'Arun Kumar', got {after['employee_name']!r}."
                )
            if after["department"] != "IT":
                sqlite_errors.append(
                    f"department expected 'IT', got {after['department']!r}."
                )
            if len(after["licenses"]) != 1:
                sqlite_errors.append(
                    f"expected one license, found {len(after['licenses'])}."
                )
            else:
                license_record = after["licenses"][0]
                for field, expected in (
                    ("license_name", "Microsoft 365"),
                    ("start_date", "2026-12-01"),
                    ("end_date", "2026-12-31"),
                ):
                    if license_record[field] != expected:
                        sqlite_errors.append(
                            f"{field} expected {expected!r}, got {license_record[field]!r}."
                        )
        if final_license_count != initial_license_count + 1:
            sqlite_errors.append(
                "The isolated database license total did not increase by exactly one."
            )
        if employee_count != 1:
            sqlite_errors.append(
                f"expected one EMP5001 row in SQLite, found {employee_count}."
            )
        if employee_license_count != 1:
            sqlite_errors.append(
                "Expected exactly one Microsoft 365 license for EMP5001 in SQLite; "
                f"found {employee_license_count}."
            )
        sqlite_status = "FAILED" if sqlite_errors else "VERIFIED"
        sqlite_reason = (
            "; ".join(sqlite_errors)
            if sqlite_errors
            else "Fresh session read EMP5001 and its Microsoft 365 license from "
            f"the isolated database {context.database_path}; all expected fields "
            "and dates matched."
        )
    except SQLAlchemyError as exc:
        logger.exception(
            "Isolated Test 1 SQLite verification failed (%s).",
            type(exc).__name__,
        )
        sqlite_reason = (
            f"Independent SQLite read-back raised {type(exc).__name__}; "
            "see backend logs for the complete error."
        )

    excel_status = "NOT VERIFIED"
    excel_reason = "Independent Master Excel read-back has not completed."
    matching_rows: list[dict[str, Any]] = []
    try:
        matching_rows = [
            row
            for row in _workbook_rows(context.workbook_path)
            if row.get("Employee ID") == "EMP5001"
            and row.get("License Name") == "Microsoft 365"
        ]
        excel_errors: list[str] = []
        if len(matching_rows) != 1:
            excel_errors.append(
                f"expected one Master Excel license row, found {len(matching_rows)}."
            )
        elif (
            matching_rows[0].get("Employee Name") != "Arun Kumar"
            or _excel_date(matching_rows[0].get("Start Date"))
            != date(2026, 12, 1)
            or _excel_date(matching_rows[0].get("End Date"))
            != date(2026, 12, 31)
        ):
            excel_errors.append(
                "Master Excel employee name, start date, or end date did not match "
                "the expected record."
            )
        excel_status = "FAILED" if excel_errors else "VERIFIED"
        excel_reason = (
            "; ".join(excel_errors)
            if excel_errors
            else "Independent read-back found exactly one EMP5001 Microsoft 365 "
            "row with the expected name and ISO start/end dates."
        )
    except (OSError, KeyError, ValueError) as exc:
        logger.exception(
            "Isolated Test 1 Master Excel verification failed (%s).",
            type(exc).__name__,
        )
        excel_reason = (
            f"Independent Master Excel read-back raised {type(exc).__name__}; "
            "see backend logs for the complete error."
        )
    db_ok = sqlite_status == "VERIFIED"
    excel_ok = excel_status == "VERIFIED"
    execution = case["executions"][-1] if case["executions"] else {}
    tool_ok = (
        execution.get("selected_tool") == "add_employee"
        and execution.get("model_called") is True
        and execution.get("verification_status") == "VERIFIED"
    )
    _log(
        case,
        "independent_verification",
        "Re-read EMP5001 from isolated SQLite and Master Excel; confirmed exactly one employee and license row.",
        sqlite=db_ok,
        master_excel=excel_ok,
        database_path=str(context.database_path),
        employee_count=employee_count,
        employee_license_count=employee_license_count,
        workbook_license_row_count=len(matching_rows),
    )
    return _set_final(
        report,
        case,
        passed=tool_ok and db_ok and excel_ok,
        tool_status="SUCCESS" if tool_ok else "FAILED",
        tool_reason=(
            "add_employee executed and its tool-level verification succeeded."
            if tool_ok
            else "add_employee was not selected or did not complete successfully."
        ),
        sqlite_status=sqlite_status,
        sqlite_reason=sqlite_reason,
        excel_status=excel_status,
        excel_reason=excel_reason,
    )


def _case2(context: TestRunContext, report: dict[str, Any], case: dict[str, Any]) -> dict[str, Any]:
    with context.session_factory() as session:
        before = _employee_snapshot(session, "EMP5001")
        before_license_count = _license_count(session)
    before_workbook_hash = hashlib.sha256(context.workbook_path.read_bytes()).hexdigest()
    result = _call_real_model(
        context,
        case,
        (
            "Attempt to add the existing employee as a duplicate. Use employee_id "
            "EMP5001, employee_name Arun Kumar, department IT, and a one-element "
            "licenses array whose item has license_name Microsoft 365, "
            "license_key Microsoft 365, "
            "start_date 2026-12-01, and end_date 2026-12-31. Use the singular "
            "field name department and ISO date strings."
        ),
    )
    initial_execution = case["executions"][-1] if case["executions"] else {}
    initial_result = result.get("result") or {}
    if (
        initial_execution.get("selected_tool") == "add_employee"
        and initial_execution.get("verification_status") == "NOT_EXECUTED"
        and initial_result.get("error") == "invalid_tool_arguments"
    ):
        _log(
            case,
            "duplicate_test_validation_retry",
            "The model-selected tool was not executed because strict argument "
            "validation rejected its arguments. Asking the real model once to "
            "retry with the validator's error details; no data was changed.",
            error_details=initial_result.get("error_details", []),
        )
        result = _call_real_model(
            context,
            case,
            (
                "The previous add_employee arguments failed validation. Correct "
                "the schema and try the same duplicate attempt once: exact "
                "top-level keys are employee_id (string), employee_name "
                "(string), department (single string, never departments), and "
                "licenses (array). The one license object must contain "
                "license_name, license_key, start_date, and end_date. Use "
                "EMP5001, Arun Kumar, IT, Microsoft 365, 2026-12-01, and "
                "2026-12-31. Do not add any other keys."
            ),
        )
    with context.session_factory() as session:
        after = _employee_snapshot(session, "EMP5001")
        after_license_count = _license_count(session)
    after_workbook_hash = hashlib.sha256(context.workbook_path.read_bytes()).hexdigest()
    execution = case["executions"][-1] if case["executions"] else {}
    result_data = result.get("result") or {}
    tool_ok = (
        execution.get("selected_tool") == "add_employee"
        and execution.get("model_called") is True
        and execution.get("verification_status") == "DUPLICATE_REJECTED"
        and result_data.get("duplicate") is True
    )
    unchanged = (
        before is not None
        and before == after
        and before_license_count == after_license_count
        and before_workbook_hash == after_workbook_hash
    )
    _log(
        case,
        "independent_verification",
        "Compared employee, license count, and workbook hash before and after duplicate request.",
        sqlite_unchanged=before == after and before_license_count == after_license_count,
        workbook_unchanged=before_workbook_hash == after_workbook_hash,
    )
    return _set_final(
        report,
        case,
        passed=tool_ok and unchanged,
        tool_status="DUPLICATE PREVENTED" if tool_ok else "FAILED",
        sqlite_status="NO CHANGE VERIFIED" if unchanged else "UNEXPECTED CHANGE",
        excel_status="NO CHANGE VERIFIED" if unchanged else "UNEXPECTED CHANGE",
    )


def _execute_test_confirmed_renewal(
    context: TestRunContext,
    case: dict[str, Any],
    arguments: dict[str, object],
) -> dict[str, Any]:
    tool = TOOL_BY_NAME["renew_license"]
    with context.session_factory() as session:
        execution = AgentExecution(
            user_input=(
                "TEST ONLY: confirm the renewal after displaying the SQLite expiry."
            ),
            model_name=settings.OLLAMA_MODEL,
            model_called=False,
            model_call_status="TEST_ONLY_CONFIRMATION",
            ai_response=(
                "Test-only confirmation supplied by the isolated Test 4 runner; "
                "this is not production confirmation."
            ),
            selected_tool=tool.name,
            tool_input_json=json.dumps(arguments, ensure_ascii=False, default=str),
            verification_status="PENDING",
        )
        session.add(execution)
        session.commit()
        execution_id = execution.id
        try:
            validated_arguments = tool_arguments(tool, arguments)
            outcome = execute_tool(
                tool,
                ToolContext(
                    session=session,
                    confirmed=True,
                    today=TEST_AS_OF,
                ),
                validated_arguments,
            )
        except (
            EmployeeManagementError,
            SQLAlchemyError,
            OSError,
            RuntimeError,
            ValueError,
        ) as exc:
            session.rollback()
            logger.exception(
                "Test-only isolated renewal confirmation failed (%s), run=%s.",
                type(exc).__name__,
                context.run_id,
            )
            execution = session.get(AgentExecution, execution_id)
            if execution is None:
                raise RuntimeError(
                    "The failed Test 4 renewal audit could not be recovered."
                ) from exc
            result = {
                "error_type": type(exc).__name__,
                "error_message": (
                    str(exc)
                    if isinstance(exc, EmployeeManagementError)
                    else "The isolated renewal failed; see backend logs for details."
                ),
            }
            execution.tool_execution_result = json.dumps(
                result, ensure_ascii=False
            )
            execution.verification_status = "FAILED"
            execution.finished_at = utc_now()
            session.commit()
            tool_result = None
        else:
            result = outcome.result
            execution.tool_execution_result = json.dumps(
                result, ensure_ascii=False, default=str
            )
            execution.database_changes = outcome.database_changes
            execution.master_excel_changes = outcome.master_excel_changes
            execution.verification_status = outcome.verification_status
            execution.finished_at = utc_now()
            session.commit()
            tool_result = result

        stored_execution = {
            "id": execution.id,
            "started_at": execution.started_at.isoformat(),
            "finished_at": execution.finished_at.isoformat(),
            "user_input": execution.user_input,
            "model_name": execution.model_name,
            "model_called": execution.model_called,
            "model_call_status": execution.model_call_status,
            "ai_response": execution.ai_response,
            "selected_tool": execution.selected_tool,
            "selection_source": "TEST_ONLY_CONFIRMATION",
            "tool_input": execution.tool_input_json,
            "tool_execution_result": execution.tool_execution_result,
            "database_changes": execution.database_changes,
            "master_excel_changes": execution.master_excel_changes,
            "email_result": execution.email_result,
            "verification_status": execution.verification_status,
        }
    case["executions"].append(stored_execution)
    _log(
        case,
        "test_only_confirmation",
        "Applied a test-only confirmation after the real model-selected tool "
        "passed SQLite preflight and displayed both expiry dates.",
        execution_id=stored_execution["id"],
        selection_source=stored_execution["selection_source"],
        verification_status=stored_execution["verification_status"],
        error_type=(result or {}).get("error_type"),
        error_message=(result or {}).get("error_message"),
    )
    return {"result": tool_result, **result} if tool_result is None else {
        "result": tool_result
    }


def _case4(
    context: TestRunContext,
    report: dict[str, Any],
    case: dict[str, Any],
) -> dict[str, Any]:
    expected_end_date = date(2027, 12, 31)
    with context.session_factory() as session:
        initial_records = session.scalars(
            select(License).where(
                License.employee_id == "EMP5001",
                License.license_key == "microsoft 365",
            )
        ).all()
        initial_end_date = (
            initial_records[0].end_date if len(initial_records) == 1 else None
        )
        initial_history_count = (
            int(
                session.scalar(
                    select(func.count()).select_from(RenewalHistory).where(
                        RenewalHistory.license_id == initial_records[0].id
                    )
                )
                or 0
            )
            if len(initial_records) == 1
            else 0
        )
        initial_workbook_hash = hashlib.sha256(
            context.workbook_path.read_bytes()
        ).hexdigest()

    model_result = _call_real_model(
        context,
        case,
        "Renew EMP5001 Microsoft 365 until 31-12-2027.",
        confirmed=False,
    )
    ai_execution = case["executions"][-1] if case["executions"] else {}
    preview = (model_result.get("result") or {}).get("confirmation_preview")
    ai_tool_selected = (
        ai_execution.get("selected_tool") == "renew_license"
        and ai_execution.get("model_called") is True
        and ai_execution.get("verification_status") == "AWAITING_CONFIRMATION"
    )
    try:
        with context.session_factory() as session:
            preconfirmation_records = session.scalars(
                select(License).where(
                    License.employee_id == "EMP5001",
                    License.license_key == "microsoft 365",
                )
            ).all()
            preconfirmation_history_count = (
                int(
                    session.scalar(
                        select(func.count()).select_from(RenewalHistory).where(
                            RenewalHistory.license_id == preconfirmation_records[0].id
                        )
                    )
                    or 0
                )
                if len(preconfirmation_records) == 1
                else -1
            )
    except SQLAlchemyError as exc:
        logger.exception(
            "Test 4 pre-confirmation SQLite check failed (%s).",
            type(exc).__name__,
        )
        preconfirmation_records = []
        preconfirmation_history_count = -1
    preconfirmation_no_write = (
        len(preconfirmation_records) == 1
        and preconfirmation_records[0].end_date == initial_end_date
        and preconfirmation_history_count == initial_history_count
        and hashlib.sha256(context.workbook_path.read_bytes()).hexdigest()
        == initial_workbook_hash
    )
    preview_ok = (
        ai_tool_selected
        and isinstance(preview, dict)
        and preview.get("employee_id") == "EMP5001"
        and preview.get("license_name") == "Microsoft 365"
        and preview.get("current_end_date")
        == (initial_end_date.isoformat() if initial_end_date else None)
        and preview.get("proposed_end_date") == expected_end_date.isoformat()
        and (model_result.get("result") or {}).get("changes_committed") is False
        and preconfirmation_no_write
    )
    case["renewal_confirmation"] = {
        "confirmation_status": (
            "TEST_ONLY_CONFIRMED" if preview_ok else "NOT_CONFIRMED"
        ),
        "confirmation_mode": "TEST_ONLY_SIMULATED",
        "model_selected_tool": ai_execution.get("selected_tool"),
        "preview": preview,
        "no_write_before_confirmation": preconfirmation_no_write,
        "reason": (
            "A real model-selected renewal was matched in isolated SQLite and "
            "the current and proposed expiry dates were displayed before the "
            "test runner supplied test-only confirmation."
            if preview_ok
            else (
                "No test-only confirmation was applied because the model did "
                "not select a valid renewal tool call or the SQLite preflight "
                "did not match the expected employee, license, and dates."
            )
        ),
    }
    if preview_ok:
        arguments = json.loads(ai_execution["tool_input"])
        confirmation_result = _execute_test_confirmed_renewal(
            context,
            case,
            arguments,
        )
    else:
        confirmation_result = {"result": None}

    sqlite_status = "NOT VERIFIED"
    sqlite_errors: list[str] = []
    try:
        with context.session_factory() as session:
            final_records = session.scalars(
                select(License).where(
                    License.employee_id == "EMP5001",
                    License.license_key == "microsoft 365",
                )
            ).all()
            final_end_date = (
                final_records[0].end_date if len(final_records) == 1 else None
            )
            matching_history = (
                session.scalars(
                    select(RenewalHistory).where(
                        RenewalHistory.employee_id == "EMP5001",
                        RenewalHistory.license_name == "Microsoft 365",
                    )
                ).all()
                if len(final_records) == 1
                else []
            )
            cycle = (
                session.scalar(
                    select(AlertHistory).where(
                        AlertHistory.employee_id == "EMP5001",
                        AlertHistory.end_date == expected_end_date,
                    )
                )
                if final_records
                else None
            )
            employee = _employee_snapshot(session, "EMP5001")
    except SQLAlchemyError as exc:
        logger.exception("Isolated Test 4 SQLite verification failed (%s).", type(exc).__name__)
        sqlite_errors.append(
            f"Fresh SQLite read-back raised {type(exc).__name__}; see backend logs."
        )
        final_records = []
        matching_history = []
        final_end_date = None
        cycle = None
        employee = None
    else:
        if len(final_records) != 1:
            sqlite_errors.append(
                f"Expected exactly one EMP5001 Microsoft 365 license, found "
                f"{len(final_records)}."
            )
        elif (
            final_records[0].employee_name != "Arun Kumar"
            or final_records[0].license_name != "Microsoft 365"
        ):
            sqlite_errors.append(
                "SQLite employee or license identity did not match the expected "
                "EMP5001 Microsoft 365 record."
            )
        if final_end_date != expected_end_date:
            sqlite_errors.append(
                f"SQLite expiry expected {expected_end_date.isoformat()}, got "
                f"{final_end_date.isoformat() if final_end_date else 'no record'}."
            )
        if len(matching_history) != 1:
            sqlite_errors.append(
                f"Expected exactly one renewal-history entry, found "
                f"{len(matching_history)}."
            )
        elif (
            matching_history[0].old_end_date != initial_end_date
            or matching_history[0].new_end_date != expected_end_date
            or matching_history[0].source != "ai_agent"
        ):
            sqlite_errors.append(
                "Renewal history did not preserve the previous expiry and "
                "expected new expiry."
            )
        if cycle is None:
            sqlite_errors.append(
                "No alert-history cycle for the renewed expiry was found."
            )
        if employee is None or len(employee.get("licenses", [])) != 1:
            sqlite_errors.append(
                "Employee read-back did not contain exactly one license."
            )
    sqlite_status = "FAILED" if sqlite_errors else "VERIFIED"

    excel_status = "NOT VERIFIED"
    excel_errors: list[str] = []
    try:
        workbook_rows = [
            row
            for row in _workbook_rows(context.workbook_path)
            if row.get("Employee ID") == "EMP5001"
            and row.get("License Name") == "Microsoft 365"
        ]
    except (OSError, KeyError, ValueError) as exc:
        logger.exception(
            "Isolated Test 4 Master Excel verification failed (%s).",
            type(exc).__name__,
        )
        workbook_rows = []
        excel_errors.append(
            f"Master Excel read-back raised {type(exc).__name__}; see backend logs."
        )
    if len(workbook_rows) != 1:
        excel_errors.append(
            f"Expected exactly one EMP5001 Microsoft 365 workbook row, found "
            f"{len(workbook_rows)}."
        )
    else:
        if workbook_rows[0].get("Employee Name") != "Arun Kumar":
            excel_errors.append(
                "Master Excel employee name did not match the expected record."
            )
        if _excel_date(workbook_rows[0].get("End Date")) != expected_end_date:
            excel_errors.append(
                "Master Excel expiry did not match the expected renewed date."
            )
    excel_status = "FAILED" if excel_errors else "VERIFIED"
    excel_ok = (
        excel_status == "VERIFIED"
        and sqlite_status == "VERIFIED"
        and final_end_date == _excel_date(workbook_rows[0].get("End Date"))
    )
    if sqlite_status == "VERIFIED" and not excel_ok:
        excel_status = "FAILED"
        excel_errors.append("Master Excel and SQLite expiry values do not agree.")

    confirmation_execution = (
        case["executions"][-1] if len(case["executions"]) > 1 else {}
    )
    tool_ok = (
        preview_ok
        and confirmation_execution.get("selected_tool") == "renew_license"
        and confirmation_execution.get("selection_source") == "TEST_ONLY_CONFIRMATION"
        and confirmation_execution.get("verification_status") == "VERIFIED"
        and (confirmation_result.get("result") or {}).get("old_end_date")
        == (initial_end_date.isoformat() if initial_end_date else None)
        and (confirmation_result.get("result") or {}).get("new_end_date")
        == expected_end_date.isoformat()
    )
    if not preview_ok and initial_end_date is not None:
        current_hash = hashlib.sha256(context.workbook_path.read_bytes()).hexdigest()
        with context.session_factory() as session:
            current_records = session.scalars(
                select(License).where(
                    License.employee_id == "EMP5001",
                    License.license_key == "microsoft 365",
                )
            ).all()
        if (
            len(current_records) != 1
            or current_records[0].end_date != initial_end_date
            or current_hash != initial_workbook_hash
        ):
            sqlite_status = "FAILED"
            sqlite_errors.append(
                "Data changed even though no valid renewal confirmation occurred."
            )
            excel_status = "FAILED"
            excel_errors.append(
                "Workbook changed even though no valid renewal confirmation occurred."
            )

    case["renewal_confirmation"]["old_expiry_recorded"] = bool(
        matching_history
        and matching_history[0].old_end_date == initial_end_date
        and matching_history[0].new_end_date == expected_end_date
    )
    _log(
        case,
        "independent_verification",
        "Independently verified unique license, old/new expiry history, renewed "
        "SQLite date, alert cycle, and matching Master Excel row.",
        sqlite_status=sqlite_status,
        sqlite_reason="; ".join(sqlite_errors) if sqlite_errors else None,
        master_excel_status=excel_status,
        master_excel_reason="; ".join(excel_errors) if excel_errors else None,
        previous_expiry=initial_end_date,
        expected_new_expiry=expected_end_date,
        matching_license_count=len(final_records),
        renewal_history_count=len(matching_history),
    )
    return _set_final(
        report,
        case,
        passed=tool_ok and sqlite_status == "VERIFIED" and excel_ok,
        tool_status="SUCCESS" if tool_ok else (
            "NO_TOOL_CALL"
            if case.get("model_response_status") == "NO_TOOL_CALL"
            else "FAILED"
        ),
        tool_reason=(
            "The model selected renew_license, SQLite preflight displayed the "
            "current and proposed expiry, and the isolated runner applied an "
            "explicit test-only confirmation."
            if tool_ok
            else case["renewal_confirmation"]["reason"]
        ),
        sqlite_status=sqlite_status,
        sqlite_reason=(
            "Independent SQLite read-back verified the renewed expiry, unique "
            "license, and renewal-history old/new dates."
            if sqlite_status == "VERIFIED"
            else "; ".join(sqlite_errors)
        ),
        excel_status=excel_status,
        excel_reason=(
            "Independent Master Excel read-back matches the renewed SQLite expiry."
            if excel_status == "VERIFIED"
            else "; ".join(excel_errors)
        ),
    )


def _case5(context: TestRunContext, report: dict[str, Any], case: dict[str, Any]) -> dict[str, Any]:
    result = _call_real_model(
        context,
        case,
        (
            "Predict how many licenses will expire in December 2026, January "
            "2027 and February 2027. Use actual dates from SQLite. Show monthly "
            "counts and explain the prediction."
        ),
    )
    forecast = result.get("result") or {}
    monthly = forecast.get("monthly_known_expiry_counts", [])
    with context.session_factory() as session:
        expected_counts = []
        for year, month in ((2026, 12), (2027, 1), (2027, 2)):
            expected_counts.append(
                int(
                    session.scalar(
                        select(func.count()).select_from(License).where(
                            License.active.is_(True),
                            func.strftime("%Y-%m", License.end_date)
                            == f"{year:04d}-{month:02d}",
                        )
                    )
                    or 0
                )
            )
    actual_months = [
        item.get("month") for item in monthly
    ]
    actual_counts = [
        item.get("known_expiry_count") for item in monthly
    ]
    db_ok = (
        forecast.get("as_of") == TEST_AS_OF.isoformat()
        and actual_months == ["2026-12", "2027-01", "2027-02"]
        and actual_counts == expected_counts
        and forecast.get("statistical_forecast_available") is False
    )
    ai_summary_ok = (
        forecast.get("ai_summary_status") == "generated_and_validated"
        and bool(forecast.get("ai_summary"))
    )
    execution = case["executions"][-1] if case["executions"] else {}
    tool_ok = (
        execution.get("selected_tool") == "get_monthly_expiry_forecast"
        and execution.get("model_called") is True
        and execution.get("verification_status") == "VERIFIED"
    )
    case["monthly_counts"] = [
        {"month": month, "count": count}
        for month, count in zip(actual_months, actual_counts, strict=False)
    ]
    case["prediction_summary"] = forecast.get("ai_summary")
    _log(
        case,
        "independent_verification",
        "Compared forecast counts to fresh SQL counts for the requested calendar months.",
        actual_counts=actual_counts,
        database_counts=expected_counts,
        ai_summary_validated=ai_summary_ok,
    )
    return _set_final(
        report,
        case,
        passed=tool_ok and db_ok and ai_summary_ok,
        tool_status="SUCCESS" if tool_ok and ai_summary_ok else "FAILED",
        sqlite_status="COUNTS VERIFIED" if db_ok else "COUNTS MISMATCH",
        excel_status="NOT REQUIRED",
    )


def _mock_smtp_send(
    context: TestRunContext,
    case: dict[str, Any],
) -> tuple[dict[str, Any], int, dict[str, Any]]:
    smtp_server = MagicMock()
    smtp_server.send_message.return_value = None
    smtp_context = MagicMock()
    smtp_context.__enter__.return_value = smtp_server
    smtp_context.__exit__.return_value = False
    smtp_client = MagicMock(return_value=smtp_context)
    smtp_client_ssl = MagicMock(return_value=smtp_context)
    with patch.multiple(
        settings,
        EMAIL_ENABLED="true",
        PROJECT_MANAGER_EMAIL="project.manager@licenseiq.test",
        SMTP_HOST="smtp.test.invalid",
        SMTP_PORT="587",
        SMTP_USERNAME="test-sender@licenseiq.test",
        SMTP_PASSWORD="test-only-not-a-secret",
        EMAIL_FROM="test-sender@licenseiq.test",
    ), patch(
        "app.services.notification_service.smtplib.SMTP",
        smtp_client,
    ), patch(
        "app.services.notification_service.smtplib.SMTP_SSL",
        smtp_client_ssl,
    ):
        result = _call_real_model(
            context,
            case,
            (
                "Explicitly send the consolidated due-license reminder to the "
                "configured Project Manager for this isolated Test 6. This is "
                "test-only confirmation to exercise the send operation; the "
                "test runner intercepts SMTP with a mock, so no external email "
                "can be delivered. Select send_manager_email; do not treat the "
                "mock transport as cancellation of the requested send."
            ),
            confirmed=True,
            allow_email_send=True,
            allowed_tool_names=("send_manager_email",),
            orchestration_source="TEST_RUNNER_DIRECTED_SEND",
        )
    send_call = smtp_server.send_message.call_args
    message = (
        send_call.args[0]
        if send_call and send_call.args
        else send_call.kwargs.get("msg")
        if send_call
        else None
    )
    to_addrs = (
        send_call.kwargs.get("to_addrs")
        if send_call and "to_addrs" in send_call.kwargs
        else send_call.args[2]
        if send_call and len(send_call.args) > 2
        else []
    )
    envelope = {
        "to_addrs": list(to_addrs or []),
        "cc": list(message.get_all("Cc", [])) if message else [],
        "bcc": list(message.get_all("Bcc", [])) if message else [],
    }
    return result, smtp_server.send_message.call_count, envelope


def _rearm_failed_test6_alert(context: TestRunContext, case: dict[str, Any]) -> None:
    with context.session_factory() as session:
        alert = session.scalar(
            select(AlertHistory)
            .where(
                AlertHistory.employee_id == "EMP5005",
                AlertHistory.end_date == TEST_AS_OF + timedelta(days=30),
                AlertHistory.status == "FAILED",
                AlertHistory.sent_at.is_(None),
            )
            .order_by(AlertHistory.id.desc())
            .limit(1)
        )
        if alert is None:
            return
        alert.status = "DUE"
        alert.error_message = None
        session.commit()
    _log(
        case,
        "test_fixture_retry",
        "Re-armed only the failed, unsent Test 6 alert cycle in this isolated "
        "test database; the failed email audit remains recorded.",
        employee_id="EMP5005",
        test_only=True,
    )


def _case6(context: TestRunContext, report: dict[str, Any], case: dict[str, Any]) -> dict[str, Any]:
    _rearm_failed_test6_alert(context, case)
    with patch.object(
        settings,
        "PROJECT_MANAGER_EMAIL",
        "project.manager@licenseiq.test",
    ):
        draft = _call_real_model(
            context,
            case,
            (
                "Prepare a draft-only renewal reminder for all licenses due "
                "today. Use the actual records in the isolated SQLite database "
                "and the configured Project Manager as the only recipient. Do "
                "not send email. No additional information is needed."
            ),
            allowed_tool_names=("generate_manager_email",),
            orchestration_source="TEST_RUNNER_DIRECTED_DRAFT",
        )
    draft_data = draft.get("result") or {}
    draft_execution = case["executions"][-1] if case["executions"] else {}
    draft_ok = (
        draft.get("tool_selected") == "generate_manager_email"
        and draft.get("tool_executed") is True
        and draft_execution.get("verification_status") == "VERIFIED"
        and draft_data.get("generated") is True
    )
    case["delivery_mode"] = "MOCK SMTP ONLY — NO EMAIL DELIVERED"
    case["test_confirmation"] = (
        "TEST ONLY — confirmation and allow_email_send are set by the isolated "
        "runner; production confirmation behavior is unchanged."
    )
    if not draft_ok:
        case["mock_smtp_calls"] = 0
        _log(
            case,
            "mock_smtp_skipped",
            "Delivery was not attempted because the AI did not produce and verify "
            "the required manager-only draft.",
            selected_tool=draft.get("tool_selected"),
            response_status=draft.get("model_response_status"),
            response_reason=draft.get("model_response_reason"),
            real_email_delivered=False,
        )
        return _set_final(
            report,
            case,
            passed=False,
            tool_status="DRAFT NOT VERIFIED; SEND NOT ATTEMPTED",
            sqlite_status="NOT VERIFIED",
            excel_status="NOT REQUIRED",
        )

    mock_send, smtp_calls, smtp_envelope = _mock_smtp_send(context, case)
    send_data = mock_send.get("result") or {}
    with context.session_factory() as session:
        audit = session.scalar(
            select(EmailAudit).order_by(EmailAudit.id.desc()).limit(1)
        )
        alert = session.scalar(
            select(AlertHistory).where(
                AlertHistory.employee_id == "EMP5005",
                AlertHistory.end_date == TEST_AS_OF + timedelta(days=30),
            )
        )
    recipient_ok = (
        draft_data.get("recipient") == "project.manager@licenseiq.test"
        and draft_data.get("cc") == []
        and draft_data.get("bcc") == []
        and audit is not None
        and audit.recipient == "project.manager@licenseiq.test"
        and json.loads(audit.alert_history_ids_json)
        and audit.status == "SENT"
    )
    mock_only = (
        smtp_calls == 1
        and send_data.get("sent") is True
        and send_data.get("recipient") == "project.manager@licenseiq.test"
        and smtp_envelope
        == {
            "to_addrs": ["project.manager@licenseiq.test"],
            "cc": [],
            "bcc": [],
        }
    )
    due_in_db = alert is not None and alert.status == "SENT"
    first_execution = case["executions"][0] if case["executions"] else {}
    last_execution = case["executions"][-1] if case["executions"] else {}
    tools_ok = (
        first_execution.get("selected_tool") == "generate_manager_email"
        and last_execution.get("selected_tool") == "send_manager_email"
        and first_execution.get("model_called") is True
        and last_execution.get("model_called") is True
    )
    case["mock_smtp_calls"] = smtp_calls
    case["mock_smtp_envelope"] = smtp_envelope
    case["email_audit"] = (
        {
            "recipient": audit.recipient,
            "status": audit.status,
            "subject": audit.subject,
            "alert_history_ids": json.loads(audit.alert_history_ids_json),
            "created_at": audit.created_at.isoformat(),
        }
        if audit
        else None
    )
    _log(
        case,
        "mock_smtp",
        "Delivery service executed against a local mock SMTP transport only.",
        mock_send_message_calls=smtp_calls,
        smtp_envelope=smtp_envelope,
        real_email_delivered=False,
        audit_status=audit.status if audit else "MISSING",
    )
    return _set_final(
        report,
        case,
        passed=tools_ok and recipient_ok and mock_only and due_in_db,
        tool_status=(
            "DRAFT GENERATED; MOCK SMTP ACCEPTED; NOT DELIVERED"
            if tools_ok and mock_only
            else "FAILED"
        ),
        sqlite_status="AUDIT VERIFIED" if recipient_ok and due_in_db else "NOT VERIFIED",
        excel_status="NOT REQUIRED",
    )


def _case7(context: TestRunContext, report: dict[str, Any], case: dict[str, Any]) -> dict[str, Any]:
    workbook_hash_before = hashlib.sha256(context.workbook_path.read_bytes()).hexdigest()
    expected_tools = [
        "get_license_records",
        "get_monthly_expiry_forecast",
        "generate_manager_email",
    ]
    original_request = (
        "Complete this isolated workflow in order: read all employee license "
        "records from SQLite, count known expiry dates for the next three months, "
        "then prepare a consolidated Project Manager email draft using actual "
        "DUE TODAY records. Do not change employee records or send email. Use "
        "one tool at a time, and do not repeat completed operations."
    )
    completed: list[dict[str, Any]] = []
    for order, expected_tool in enumerate(expected_tools, start=1):
        prompt = original_request
        if completed:
            prompt += (
                "\nVerified completed tool results: "
                + json.dumps(completed, ensure_ascii=False, default=str)
                + "\nContinue the original workflow. Based on its requested order "
                "and these results, select only the next required tool. Do not "
                "repeat completed operations."
            )
        with patch.object(
            settings,
            "PROJECT_MANAGER_EMAIL",
            "project.manager@licenseiq.test",
        ):
            result = _call_real_model(
                context,
                case,
                prompt,
                allowed_tool_names=tuple(expected_tools),
                orchestration_source="MODEL_ORCHESTRATED_WORKFLOW",
            )
        execution = case["executions"][-1] if case["executions"] else {}
        if (
            result.get("tool_selected") != expected_tool
            or not result.get("tool_executed")
            or execution.get("verification_status") != "VERIFIED"
        ):
            case["autonomous_planning_status"] = (
                f"FAILED — the model did not select and verify workflow step {order}."
            )
            case["workflow_steps"] = [
                {
                    "order": index + 1,
                    "tool": item.get("selected_tool"),
                    "selection_source": item.get("selection_source"),
                    "orchestration_source": item.get("orchestration_source"),
                    "verification_status": item.get("verification_status"),
                }
                for index, item in enumerate(case["executions"])
            ]
            _log(
                case,
                "workflow_stopped",
                "Stopped when the model did not select and verify the next "
                "required operation; no later workflow steps were attempted.",
                expected_tool=expected_tool,
                selected_tool=result.get("tool_selected"),
                response_status=result.get("model_response_status"),
                response_reason=result.get("model_response_reason"),
                email_sent=False,
            )
            return _set_final(
                report,
                case,
                passed=False,
                tool_status=f"WORKFLOW STOPPED AT STEP {order}; LATER STEPS NOT ATTEMPTED",
                sqlite_status="NOT FULLY VERIFIED",
                excel_status="UNCHANGED; NO WORKBOOK WRITE REQUIRED",
            )
        completed.append(
            {
                "tool": expected_tool,
                "result": result.get("result"),
                "verification_status": execution.get("verification_status"),
            }
        )

    read_data = completed[0]["result"] or {}
    records = read_data.get("records", [])
    forecast_data = completed[1]["result"] or {}
    draft_data = completed[2]["result"] or {}

    with context.session_factory() as session:
        database_records = session.execute(
            select(License.employee_id, License.license_name, License.end_date)
            .where(License.active.is_(True))
        ).all()
    read_set = {
        (item.get("employee_id"), item.get("license_name"), item.get("end_date"))
        for item in records
    }
    database_set = {
        (employee_id, license_name, end_date.isoformat())
        for employee_id, license_name, end_date in database_records
    }
    sqlite_ok = (
        read_data.get("count") == len(database_records)
        and read_set == database_set
    )
    expected_months = ("2026-12", "2027-01", "2027-02")
    forecast_months = forecast_data.get("monthly_known_expiry_counts", [])
    with context.session_factory() as session:
        expected_counts = [
            int(
                session.scalar(
                    select(func.count()).select_from(License).where(
                        License.active.is_(True),
                        func.strftime("%Y-%m", License.end_date) == month,
                    )
                )
                or 0
            )
            for month in expected_months
        ]
    forecast_ok = (
        forecast_data.get("as_of") == TEST_AS_OF.isoformat()
        and [item.get("month") for item in forecast_months]
        == list(expected_months)
        and [item.get("known_expiry_count") for item in forecast_months]
        == expected_counts
        and forecast_data.get("statistical_forecast_available") is False
        and forecast_data.get("ai_summary_status") == "generated_and_validated"
    )
    draft_ok = (
        draft_data.get("generated") is True
        and draft_data.get("due_count", 0) > 0
        and draft_data.get("records")
        and not draft_data.get("cc")
        and not draft_data.get("bcc")
        and draft_data.get("recipient") == "project.manager@licenseiq.test"
    )
    workbook_hash_after = hashlib.sha256(context.workbook_path.read_bytes()).hexdigest()
    workbook_unchanged = workbook_hash_before == workbook_hash_after
    selected_tools = [
        execution.get("selected_tool")
        for execution in case["executions"]
    ]
    tools_ok = (
        selected_tools == expected_tools
        and all(execution.get("model_called") for execution in case["executions"])
        and all(
            execution.get("orchestration_source") == "MODEL_ORCHESTRATED_WORKFLOW"
            for execution in case["executions"]
        )
        and all(
            execution.get("verification_status") == "VERIFIED"
            for execution in case["executions"]
        )
    )
    email_delivery_forbidden = not any(
        execution.get("selected_tool") == "send_manager_email"
        for execution in case["executions"]
    )
    case["autonomous_planning_status"] = (
        "VERIFIED — the model selected each next tool from the full workflow "
        "tool set after receiving prior verified results."
        if tools_ok
        else "FAILED — the model-selected workflow did not complete in verified order."
    )
    case["workflow_steps"] = [
        {
            "order": index + 1,
            "tool": execution.get("selected_tool"),
            "selection_source": execution.get("selection_source"),
            "orchestration_source": execution.get("orchestration_source"),
            "verification_status": execution.get("verification_status"),
            "finished_at": execution.get("finished_at"),
        }
        for index, execution in enumerate(case["executions"])
    ]
    _log(
        case,
        "independent_verification",
        "Verified model-selected workflow order against isolated SQLite facts "
        "and a draft-only email.",
        selected_tools=selected_tools,
        sqlite=sqlite_ok,
        forecast=forecast_ok,
        email_draft=draft_ok,
        email_sent=False,
        master_workbook_unchanged=workbook_unchanged,
    )
    return _set_final(
        report,
        case,
        passed=(
            tools_ok
            and sqlite_ok
            and forecast_ok
            and draft_ok
            and workbook_unchanged
            and email_delivery_forbidden
        ),
        tool_status=(
            "MODEL-SELECTED WORKFLOW VERIFIED; DRAFT PREPARED; NOT SENT"
            if tools_ok and draft_ok
            else "FAILED"
        ),
        sqlite_status=(
            "VERIFIED" if sqlite_ok and forecast_ok and draft_ok else "NOT VERIFIED"
        ),
        excel_status=(
            "UNCHANGED; VERIFIED"
            if workbook_unchanged and email_delivery_forbidden
            else "UNEXPECTED CHANGE"
        ),
    )


def run_test_case(run_id: str, test_id: str) -> dict[str, Any]:
    if test_id == "test3":
        raise ValueError("Test 3 requires the preview step, then explicit import confirmation.")
    directory = _run_directory(run_id)
    report = _read_report(directory)
    case = _require_case(report, test_id)
    if case["status"] == "RUNNING":
        raise ValueError("This test case is already running.")
    if test_id == "test2" and report["tests"]["test1"]["final_result"] != "PASS":
        raise ValueError("Run and pass Test 1 before testing duplicate detection.")
    if test_id == "test4" and report["tests"]["test1"]["final_result"] != "PASS":
        raise ValueError("Run and pass Test 1 before renewing EMP5001.")
    if test_id in {"test5", "test6", "test7"}:
        prerequisites = ("test1", "test3", "test4")
        if any(report["tests"][item]["final_result"] != "PASS" for item in prerequisites):
            raise ValueError("Pass Tests 1, 3, and 4 before running this test.")

    case["status"] = "RUNNING"
    case["started_at"] = _now()
    case["finished_at"] = None
    case["model_calls"] = []
    case["executions"] = []
    case["logs"] = []
    case["final_result"] = "PENDING"
    _save_report(report)

    try:
        with _open_run(run_id) as context:
            if test_id == "test1":
                return _case1(context, report, case)
            if test_id == "test2":
                return _case2(context, report, case)
            if test_id == "test4":
                return _case4(context, report, case)
            if test_id == "test5":
                return _case5(context, report, case)
            if test_id == "test6":
                return _case6(context, report, case)
            if test_id == "test7":
                return _case7(context, report, case)
    except (OSError, ValueError, RuntimeError) as exc:
        logger.exception("Isolated AI agent test %s failed.", test_id)
        case["status"] = "FAIL"
        case["final_result"] = "FAIL"
        case["finished_at"] = _now()
        case["error"] = f"{type(exc).__name__}: {exc}"
        _log(case, "test_error", "Test execution failed.", error_type=type(exc).__name__)
        _refresh_model_observations(case)
        _save_report(report)
        return _public_report(report)
    raise ValueError("The requested test case is not supported.")
