from datetime import date
from io import BytesIO
import hashlib
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from openpyxl import Workbook, load_workbook
from pydantic import ValidationError
from sqlalchemy import create_engine, event, select
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

import httpx2

from app.ai.ollama_client import AIReadTimeoutError
from app.agent.employee_agent import run_employee_agent
from app.agent.employee_tools import TOOL_BY_NAME, UploadedExcel, tool_arguments
from app.config import Settings, settings
from app.database.db import init_db
from app.database.models import (
    AgentExecution,
    AlertHistory,
    Base,
    EmailAudit,
    Employee,
    ImportHistory,
    License,
    RenewalHistory,
)
from app.services.employee_management_service import (
    DuplicateEmployeeLicenseError,
    add_employee_with_licenses,
)
from app.services.ai_content_service import ManagerEmailCopy


TODAY = date(2026, 11, 27)


def ollama_tool_response(name: str, arguments: dict[str, object]) -> MagicMock:
    response = MagicMock()
    response.raise_for_status.return_value = None
    response.json.return_value = {
        "model": "qwen3:1.7b",
        "done": True,
        "message": {
            "role": "assistant",
            "content": "",
            "tool_calls": [
                {
                    "function": {
                        "name": name,
                        "arguments": arguments,
                    }
                }
            ],
        }
    }
    return response


def ollama_json_response(content: dict[str, object]) -> MagicMock:
    response = MagicMock()
    response.raise_for_status.return_value = None
    response.json.return_value = {
        "message": {
            "role": "assistant",
            "content": json.dumps(content),
        }
    }
    return response


class AIAgentFrameworkTests(unittest.TestCase):
    def setUp(self) -> None:
        self.settings_patcher = patch.multiple(
            settings,
            AI_ENABLED="true",
            AI_PROVIDER="ollama",
            AI_TIMEOUT_SECONDS="10",
            OLLAMA_READ_TIMEOUT_SECONDS=10,
            OLLAMA_BASE_URL="http://localhost:11434",
            OLLAMA_MODEL="qwen3:1.7b",
            EMAIL_ENABLED="true",
            PROJECT_MANAGER_EMAIL="manager@example.test",
        )
        self.settings_patcher.start()
        self.master_temp_dir = tempfile.TemporaryDirectory()
        self.master_workbook_path = (
            f"{self.master_temp_dir.name}\\LicenseIQ_Master.xlsx"
        )
        self.engine = create_engine(
            "sqlite://",
            connect_args={"check_same_thread": False},
            poolclass=StaticPool,
        )

        @event.listens_for(self.engine, "connect")
        def enable_foreign_keys(connection: object, _: object) -> None:
            connection.execute("PRAGMA foreign_keys=ON")

        init_db(self.engine)
        self.session_factory = sessionmaker(
            bind=self.engine,
            autoflush=False,
            expire_on_commit=False,
            class_=Session,
            info={"master_workbook_path": self.master_workbook_path},
        )

    def tearDown(self) -> None:
        Base.metadata.drop_all(self.engine)
        self.engine.dispose()
        self.master_temp_dir.cleanup()
        self.settings_patcher.stop()

    def test_generic_ai_timeout_does_not_set_ollama_read_timeout(self) -> None:
        with patch.dict(os.environ, {"AI_TIMEOUT_SECONDS": "50"}, clear=True):
            configured = Settings()

        self.assertEqual(configured.AI_TIMEOUT_SECONDS, "50")
        self.assertEqual(configured.OLLAMA_READ_TIMEOUT_SECONDS, 180)

    def _run_model_tool(
        self,
        tool_name: str,
        arguments: dict[str, object],
        request: str,
        *,
        confirmed: bool = False,
        today: date = TODAY,
        responses: list[MagicMock] | None = None,
        uploaded_excel: UploadedExcel | None = None,
    ) -> tuple[dict[str, object], MagicMock]:
        call_responses = responses or [ollama_tool_response(tool_name, arguments)]
        with patch(
            "app.ai.ollama_client.httpx2.post",
            side_effect=call_responses,
        ) as post, self.session_factory() as session:
            result = run_employee_agent(
                session,
                request,
                confirmed=confirmed,
                today=today,
                uploaded_excel=uploaded_excel,
            )
        return result, post

    def _add_existing_employee(self, employee_id: str = "EMP001") -> None:
        with self.session_factory() as session:
            add_employee_with_licenses(
                session,
                employee_id=employee_id,
                employee_name="Ada Example",
                department="Engineering",
                licenses=[
                    {
                        "license_name": "Microsoft 365",
                        "license_key": "Microsoft 365",
                        "start_date": date(2026, 1, 1),
                        "end_date": date(2026, 12, 27),
                    },
                    {
                        "license_name": "GitHub Enterprise",
                        "license_key": "GitHub Enterprise",
                        "start_date": date(2026, 1, 1),
                        "end_date": date(2027, 1, 31),
                    },
                ],
            )

    def test_ai_tool_call_adds_employee_and_verifies_sqlite_and_master_excel(self) -> None:
        arguments = {
            "employee_id": "EMP100",
            "employee_name": "Taylor Example",
            "department": "Security",
            "licenses": [
                {
                    "license_name": "Microsoft 365",
                    "license_key": "Microsoft 365",
                    "start_date": "2026-01-01",
                    "end_date": "2027-01-01",
                }
            ],
        }
        result, post = self._run_model_tool(
            "add_employee",
            arguments,
            "Add Taylor in Security with a Microsoft 365 license.",
        )

        self.assertEqual(result["report"]["AI MODEL CALLED"], "YES")
        self.assertEqual(result["report"]["TOOL EXECUTED"], "YES")
        self.assertEqual(result["report"]["DATABASE UPDATED"], "YES")
        self.assertEqual(result["report"]["EXCEL UPDATED"], "YES")
        self.assertEqual(result["report"]["FINAL VERIFICATION"], "VERIFIED")
        self.assertEqual(result["ai_request_attempted"], True)
        self.assertEqual(result["ai_http_response_received"], True)
        self.assertEqual(result["ai_model_completed"], True)
        self.assertEqual(result["actual_model_name"], "qwen3:1.7b")
        self.assertGreaterEqual(result["model_latency_ms"], 0)
        self.assertEqual(result["tool_selected"], "add_employee")
        self.assertEqual(result["tool_executed"], True)
        self.assertEqual(result["ollama_endpoint"], "http://localhost:11434/api/chat")
        self.assertEqual(post.call_count, 1)
        call_payload = post.call_args.kwargs["json"]
        self.assertEqual(call_payload["model"], "qwen3:1.7b")
        self.assertIs(call_payload["think"], False)
        self.assertIn("YYYY-MM-DD", call_payload["messages"][0]["content"])
        self.assertTrue(call_payload["tools"])
        tool_names = {
            spec["function"]["name"] for spec in call_payload["tools"]
        }
        self.assertEqual(
            tool_names,
            {"add_employee", "ask_clarification", "reject_request"},
        )
        self.assertNotIn("execute_sql", tool_names)

        with self.session_factory() as session:
            employee = session.get(Employee, "EMP100")
            license_record = session.scalar(select(License))
            audit = session.get(AgentExecution, result["execution_id"])
            self.assertEqual(employee.employee_name, "Taylor Example")
            self.assertEqual(employee.department, "Security")
            self.assertEqual(license_record.license_name, "Microsoft 365")
            self.assertTrue(audit.model_called)
            self.assertEqual(audit.selected_tool, "add_employee")
            self.assertEqual(audit.verification_status, "VERIFIED")
            self.assertIn("employee_id", audit.tool_input_json)

        workbook = load_workbook(
            self.master_workbook_path,
            read_only=True,
            data_only=True,
        )
        try:
            rows = list(workbook["Master"].iter_rows(values_only=True))
            self.assertEqual(len(rows), 2)
            self.assertIn("Renewal History", workbook.sheetnames)
            self.assertEqual(rows[1][0], "EMP100")
        finally:
            workbook.close()

    def test_duplicate_employee_license_is_rejected_without_database_change(self) -> None:
        self._add_existing_employee()
        arguments = {
            "employee_id": "EMP001",
            "employee_name": "Ada Example",
            "department": "Engineering",
            "licenses": [
                {
                    "license_name": "Microsoft 365",
                    "license_key": "Microsoft 365",
                    "start_date": "2026-01-01",
                    "end_date": "2027-01-01",
                }
            ],
        }
        result, post = self._run_model_tool(
            "add_employee",
            arguments,
            "Add the Microsoft 365 license for EMP001.",
        )

        self.assertEqual(
            result["report"]["FINAL VERIFICATION"],
            "DUPLICATE_REJECTED",
        )
        self.assertEqual(result["report"]["DATABASE UPDATED"], "NO")
        self.assertIn("Duplicate prevented", result["response"])
        available_tools = {
            item["function"]["name"]
            for item in post.call_args.kwargs["json"]["tools"]
        }
        self.assertIn("add_employee", available_tools)
        self.assertNotIn("preview_employee_excel_mapping", available_tools)
        with self.session_factory() as session:
            records = session.scalars(
                select(License).where(License.employee_id == "EMP001")
            ).all()
            self.assertEqual(len(records), 2)

    def test_duplicate_identity_uses_employee_normalized_license_name_and_end_date(self) -> None:
        self._add_existing_employee()
        with self.session_factory() as session:
            original = session.scalars(
                select(License).where(License.employee_id == "EMP001")
            ).all()

        before_workbook = hashlib.sha256(
            Path(self.master_workbook_path).read_bytes()
        ).hexdigest()
        with self.session_factory() as session:
            with self.assertRaises(DuplicateEmployeeLicenseError):
                add_employee_with_licenses(
                    session,
                    employee_id="EMP001",
                    employee_name="Ada Example",
                    department="Engineering",
                    licenses=[
                        {
                            "license_name": "  MICROSOFT   365 ",
                            "license_key": "A distinct alias",
                            "start_date": date(2026, 2, 1),
                            "end_date": date(2026, 12, 27),
                        }
                    ],
                    source="test",
                )

        with self.session_factory() as session:
            after = session.scalars(
                select(License).where(License.employee_id == "EMP001")
            ).all()
            self.assertEqual(len(after), len(original))
            self.assertEqual(
                [(record.license_name, record.license_key, record.end_date) for record in after],
                [(record.license_name, record.license_key, record.end_date) for record in original],
            )
        after_workbook = hashlib.sha256(
            Path(self.master_workbook_path).read_bytes()
        ).hexdigest()
        self.assertEqual(after_workbook, before_workbook)

    def test_update_requires_confirmation_and_updates_all_employee_license_names(self) -> None:
        self._add_existing_employee()
        arguments = {
            "employee_id": "EMP001",
            "employee_name": "Ada Lovelace",
            "department": "Research",
        }
        preview, _ = self._run_model_tool(
            "update_employee",
            arguments,
            "Update EMP001's name and department.",
        )
        self.assertEqual(
            preview["report"]["FINAL VERIFICATION"],
            "AWAITING_CONFIRMATION",
        )
        with self.session_factory() as session:
            self.assertEqual(session.get(Employee, "EMP001").employee_name, "Ada Example")

        result, _ = self._run_model_tool(
            "update_employee",
            arguments,
            "Confirm update EMP001's name and department.",
            confirmed=True,
        )
        self.assertEqual(result["report"]["FINAL VERIFICATION"], "VERIFIED")
        self.assertEqual(result["report"]["DATABASE UPDATED"], "YES")
        with self.session_factory() as session:
            employee = session.get(Employee, "EMP001")
            licenses = session.scalars(
                select(License).where(License.employee_id == "EMP001")
            ).all()
            self.assertEqual(employee.employee_name, "Ada Lovelace")
            self.assertEqual(employee.department, "Research")
            self.assertTrue(
                all(record.employee_name == "Ada Lovelace" for record in licenses)
            )

    def test_missing_add_fields_asks_for_clarification_without_mutating_data(self) -> None:
        result, _ = self._run_model_tool(
            "add_employee",
            {
                "employee_id": "EMP200",
                "employee_name": "Casey Example",
                "licenses": [
                    {
                        "license_name": "Product",
                        "license_key": "Product",
                    }
                ],
            },
            "Add Casey.",
        )
        self.assertEqual(result["report"]["TOOL EXECUTED"], "NO")
        self.assertEqual(result["report"]["DATABASE UPDATED"], "NO")
        self.assertIn("required information", result["response"])
        with self.session_factory() as session:
            self.assertIsNone(session.get(Employee, "EMP200"))

    def test_ai_excel_import_maps_aliases_and_reports_invalid_dates(self) -> None:
        workbook = Workbook()
        worksheet = workbook.active
        worksheet.append(
            [
                "Employee Number",
                "Full Name",
                "Dept",
                "Product",
                "Valid From",
                "Expiration Date",
                "Cost Center",
            ]
        )
        worksheet.append(
            [
                "EMP250",
                "Jordan Example",
                "Operations",
                "Cloud Suite",
                "2026-01-01",
                "2027-01-01",
                "CC-OPS",
            ]
        )
        worksheet.append(
            [
                "EMP251",
                "Jamie Example",
                "Operations",
                "Cloud Suite",
                "2026-01-01",
                "not-a-date",
                "CC-OPS",
            ]
        )
        content = BytesIO()
        workbook.save(content)
        workbook.close()
        upload = UploadedExcel("employee-import.xlsx", content.getvalue())

        result, post = self._run_model_tool(
            "import_employee_excel",
            {},
            "Import the attached employee workbook.",
            uploaded_excel=upload,
        )

        summary = result["result"]
        self.assertEqual(post.call_count, 1)
        self.assertEqual(result["report"]["AI MODEL CALLED"], "YES")
        self.assertEqual(result["report"]["TOOL EXECUTED"], "YES")
        self.assertEqual(result["report"]["DATABASE UPDATED"], "YES")
        self.assertEqual(result["report"]["EXCEL UPDATED"], "YES")
        self.assertEqual(result["report"]["FINAL VERIFICATION"], "VERIFIED")
        self.assertEqual(summary["inserted_rows"], 1)
        self.assertEqual(summary["invalid_rows"], 1)
        self.assertEqual(summary["validation_failures"], 1)
        self.assertIn("End Date", summary["row_errors"][0]["messages"][0])

        with self.session_factory() as session:
            employee = session.get(Employee, "EMP250")
            license_record = session.scalar(select(License))
            import_record = session.get(
                ImportHistory,
                summary["import_history_id"],
            )
            self.assertEqual(employee.employee_name, "Jordan Example")
            self.assertEqual(
                json.loads(license_record.extra_data_json)["Cost Center"],
                "CC-OPS",
            )
            self.assertIsNotNone(import_record)

        exported = load_workbook(
            self.master_workbook_path,
            read_only=True,
            data_only=True,
        )
        try:
            rows = list(exported["Master"].iter_rows(values_only=True))
            headers = rows[0]
            self.assertIn("Cost Center", headers)
            self.assertEqual(rows[1][headers.index("Cost Center")], "CC-OPS")
        finally:
            exported.close()

    def test_invalid_import_tool_arguments_are_reported_without_execution(self) -> None:
        workbook = Workbook()
        worksheet = workbook.active
        worksheet.append(["Employee ID", "Employee Name"])
        content = BytesIO()
        workbook.save(content)
        workbook.close()
        result, post = self._run_model_tool(
            "import_employee_excel",
            {"employee_id_column": "Staff Code"},
            "Import the attached employee workbook.",
            uploaded_excel=UploadedExcel("unused.xlsx", content.getvalue()),
        )

        self.assertEqual(post.call_count, 1)
        self.assertEqual(result["report"]["TOOL EXECUTED"], "NO")
        self.assertEqual(result["report"]["DATABASE UPDATED"], "NO")
        self.assertEqual(result["result"]["error"], "invalid_tool_arguments")
        self.assertEqual(result["result"]["error_type"], "ValidationError")
        self.assertEqual(
            result["result"]["error_details"],
            [
                {
                    "location": "employee_id_column",
                    "type": "extra_forbidden",
                    "message": "Extra inputs are not permitted",
                }
            ],
        )
        with self.session_factory() as session:
            self.assertEqual(
                session.scalar(select(ImportHistory.id)),
                None,
            )
            self.assertEqual(session.scalar(select(License.id)), None)

    def test_excel_mapping_tool_schema_matches_argument_validation_and_preview(self) -> None:
        tool = TOOL_BY_NAME["preview_employee_excel_mapping"]
        schema = tool.ollama_schema()["function"]["parameters"]
        required = set(schema["required"])
        self.assertTrue(
            {
                "worksheet_name",
                "employee_id_column",
                "employee_name_column",
                "license_identity_column",
                "license_identity_type",
                "start_date_column",
                "end_date_column",
            }.issubset(required)
        )
        self.assertNotIn("department_column", required)

        model_arguments = {
            "worksheet_name": "Employee Upload",
            "employee_id_column": "Staff Code",
            "employee_name_column": "Employee",
            "department_column": "",
            "license_identity_column": "Certificate",
            "license_identity_type": "license_name",
            "start_date_column": "Valid From",
            "end_date_column": "Valid Until",
        }
        validated = tool_arguments(tool, model_arguments)
        self.assertEqual(validated.license_identity_column, "Certificate")
        self.assertEqual(validated.license_identity_type, "license_name")
        with self.assertRaises(ValidationError):
            tool_arguments(
                tool,
                {
                    key: value
                    for key, value in model_arguments.items()
                    if key not in {
                        "license_identity_column",
                        "license_identity_type",
                    }
                },
            )

        workbook = Workbook()
        worksheet = workbook.active
        worksheet.title = "Employee Upload"
        worksheet.append(
            [
                "Staff Code",
                "Employee",
                "Team",
                "Certificate",
                "Valid From",
                "Valid Until",
            ]
        )
        worksheet.append(
            ["EMP901", "Valid Example", "IT", "Product", date(2026, 12, 1), date(2026, 12, 31)]
        )
        worksheet.append(
            ["EMP902", "Invalid Date", "IT", "Product", date(2026, 12, 1), "31-13-2026"]
        )
        worksheet.append(
            ["EMP903", None, "IT", "Product", date(2026, 12, 1), date(2026, 12, 31)]
        )
        content = BytesIO()
        workbook.save(content)
        workbook.close()
        result, post = self._run_model_tool(
            "preview_employee_excel_mapping",
            model_arguments,
            "Infer mappings from the attached workbook headers and validate every row.",
            uploaded_excel=UploadedExcel("mapping-preview.xlsx", content.getvalue()),
        )

        self.assertEqual(post.call_count, 1)
        preview = result["result"]
        self.assertEqual(result["report"]["TOOL EXECUTED"], "YES")
        self.assertEqual(preview["worksheet"], "Employee Upload")
        self.assertEqual(preview["valid_rows"], 1)
        self.assertEqual(preview["invalid_rows"], 2)
        self.assertEqual(preview["unmapped_columns"], [])
        self.assertEqual(preview["required_fields_missing"], [])
        self.assertEqual(
            {item["source"]: item["target"] for item in preview["mapping"]},
            {
                "Staff Code": "Employee ID",
                "Employee": "Employee Name",
                "Team": "Department",
                "Certificate": "License Name",
                "Valid From": "Start Date",
                "Valid Until": "End Date",
            },
        )
        department_mapping = next(
            item for item in preview["mapping"] if item["target"] == "Department"
        )
        self.assertEqual(
            department_mapping["reason"],
            "Optional header matched a configured workbook alias.",
        )
        row_messages = [
            message
            for issue in preview["row_errors"]
            for message in issue["messages"]
        ]
        self.assertTrue(any("End Date" in message for message in row_messages))
        self.assertTrue(any("Employee Name" in message for message in row_messages))
        with self.session_factory() as session:
            self.assertIsNone(session.get(Employee, "EMP901"))
            self.assertIsNone(session.get(Employee, "EMP902"))
            self.assertIsNone(session.get(Employee, "EMP903"))

    def test_renewal_preserves_old_expiry_and_starts_new_alert_cycle(self) -> None:
        self._add_existing_employee()
        arguments = {
            "employee_id": "EMP001",
            "license_name": "Microsoft 365",
            "new_end_date": "2027-12-29",
        }
        with patch(
            "app.services.employee_management_service.get_today",
            return_value=TODAY,
        ):
            preview, _ = self._run_model_tool(
                "renew_license",
                arguments,
                "Renew EMP001 Microsoft 365 until 29 December 2027.",
            )
            result, _ = self._run_model_tool(
                "renew_license",
                arguments,
                "Confirm the renewal of EMP001 Microsoft 365 until 29 December 2027.",
                confirmed=True,
            )

        self.assertEqual(
            preview["report"]["FINAL VERIFICATION"],
            "AWAITING_CONFIRMATION",
        )
        self.assertIn("Current expiry: 2026-12-27", preview["response"])
        self.assertIn("Proposed expiry: 2027-12-29", preview["response"])
        self.assertEqual(
            preview["result"]["confirmation_preview"],
            {
                "employee_id": "EMP001",
                "license_name": "Microsoft 365",
                "current_end_date": "2026-12-27",
                "proposed_end_date": "2027-12-29",
            },
        )
        self.assertFalse(preview["result"]["changes_committed"])
        self.assertEqual(result["report"]["FINAL VERIFICATION"], "VERIFIED")
        with self.session_factory() as session:
            license_record = session.scalar(
                select(License).where(
                    License.employee_id == "EMP001",
                    License.license_key == "microsoft 365",
                )
            )
            history = session.scalar(
                select(RenewalHistory).where(
                    RenewalHistory.license_id == license_record.id
                )
            )
            cycles = session.scalars(
                select(AlertHistory).where(
                    AlertHistory.license_id == license_record.id
                )
            ).all()
            self.assertEqual(license_record.end_date, date(2027, 12, 29))
            self.assertEqual(history.old_end_date, date(2026, 12, 27))
            self.assertEqual(history.new_end_date, date(2027, 12, 29))
            self.assertTrue(
                any(cycle.end_date == date(2027, 12, 29) for cycle in cycles)
            )

    def test_expiry_status_tool_is_deterministic_and_labels_due_today(self) -> None:
        result, _ = self._run_model_tool(
            "calculate_expiry_status",
            {"end_date": "2026-12-27"},
            "Check the expiry status for 27 December 2026.",
        )
        self.assertEqual(result["result"]["status"], "DUE TODAY")
        self.assertEqual(result["result"]["alert_date"], TODAY.isoformat())
        self.assertTrue(result["result"]["notification_eligible"])

    def test_monthly_counts_are_database_facts_and_ai_summary_is_checked(self) -> None:
        with self.session_factory() as session:
            add_employee_with_licenses(
                session,
                employee_id="EMP300",
                employee_name="Morgan Example",
                department="Operations",
                licenses=[
                    {
                        "license_name": "December License",
                        "start_date": date(2026, 1, 1),
                        "end_date": date(2026, 12, 12),
                    },
                    {
                        "license_name": "January License",
                        "start_date": date(2026, 1, 1),
                        "end_date": date(2027, 1, 12),
                    },
                ],
            )
        responses = [
            ollama_tool_response(
                "get_monthly_expiry_forecast",
                {"months": 3},
            ),
            ollama_json_response(
                {"summary": "workload distributed across months"}
            ),
        ]
        result, post = self._run_model_tool(
            "get_monthly_expiry_forecast",
            {"months": 3},
            "Forecast license renewals for the next three months.",
            responses=responses,
        )
        forecast = result["result"]
        self.assertEqual(post.call_count, 2)
        self.assertEqual(
            [month["known_expiry_count"] for month in forecast["monthly_known_expiry_counts"]],
            [1, 1, 0],
        )
        self.assertFalse(forecast["statistical_forecast_available"])
        self.assertIn("no new expiry dates were predicted", forecast["limitation"])
        self.assertEqual(
            forecast["ai_summary_status"],
            "generated_and_validated",
        )

    def test_ai_email_copy_uses_actual_due_data_without_sending(self) -> None:
        self._add_existing_employee()
        response = ollama_json_response(
            {
                "subject": "License renewal review",
                "introduction": "Please review the verified records below.",
            }
        )
        responses = [
            ollama_tool_response("generate_manager_email", {}),
            response,
        ]
        result, post = self._run_model_tool(
            "generate_manager_email",
            {},
            "Prepare the manager email for due licenses.",
            responses=responses,
        )
        self.assertEqual(post.call_count, 2)
        candidate_tools = {
            item["function"]["name"]
            for item in post.call_args_list[0].kwargs["json"]["tools"]
        }
        self.assertIn("generate_manager_email", candidate_tools)
        self.assertNotIn("send_manager_email", candidate_tools)
        content_payload = post.call_args_list[1].kwargs["json"]
        self.assertIs(content_payload["think"], False)
        self.assertNotIn("EMP001", content_payload["messages"][1]["content"])
        self.assertNotIn("Ada Example", content_payload["messages"][1]["content"])
        self.assertNotIn(
            TODAY.isoformat(),
            content_payload["messages"][1]["content"],
        )
        self.assertEqual(result["result"]["recipient"], "manager@example.test")
        self.assertEqual(result["result"]["cc"], [])
        self.assertEqual(result["result"]["bcc"], [])
        self.assertEqual(result["result"]["due_count"], 1)
        self.assertEqual(
            result["result"]["records"][0]["employee_id"],
            "EMP001",
        )
        self.assertEqual(result["report"]["EMAIL SENT"], "NO")

    def test_ai_send_tool_sends_one_manager_only_email_and_audits_it(self) -> None:
        self._add_existing_employee()
        smtp_server = MagicMock()
        smtp = MagicMock()
        smtp.return_value.__enter__.return_value = smtp_server
        smtp_server.send_message.return_value = None
        response = ollama_tool_response("send_manager_email", {})
        with patch.multiple(
            settings,
            EMAIL_ENABLED="true",
            PROJECT_MANAGER_EMAIL="manager@example.test",
            SMTP_HOST="smtp.example.test",
            SMTP_PORT="587",
            SMTP_USERNAME="sender@example.test",
            SMTP_PASSWORD="test-secret",
            EMAIL_FROM="sender@example.test",
        ), patch(
            "app.ai.ollama_client.httpx2.post",
            return_value=response,
        ) as model_call, patch(
            "app.services.notification_service.smtplib.SMTP",
            smtp,
        ), patch(
            "app.services.notification_service.generate_manager_email_copy",
            return_value=ManagerEmailCopy(
                subject="License expiry review",
                introduction="Please review these verified license records.",
            ),
        ):
            with self.session_factory() as session:
                result = run_employee_agent(
                    session,
                    "Send the consolidated due-license email to the manager.",
                    confirmed=True,
                    allow_email_send=True,
                    today=TODAY,
                )

        self.assertEqual(model_call.call_count, 1)
        candidate_tools = {
            item["function"]["name"]
            for item in model_call.call_args.kwargs["json"]["tools"]
        }
        self.assertIn("send_manager_email", candidate_tools)
        self.assertNotIn("generate_manager_email", candidate_tools)
        self.assertEqual(result["report"]["AI MODEL CALLED"], "YES")
        self.assertEqual(result["report"]["TOOL EXECUTED"], "YES")
        self.assertEqual(result["report"]["EMAIL SENT"], "YES")
        self.assertEqual(result["report"]["FINAL VERIFICATION"], "VERIFIED")
        self.assertEqual(smtp_server.send_message.call_count, 1)
        _, smtp_kwargs = smtp_server.send_message.call_args
        self.assertEqual(smtp_kwargs["to_addrs"], ["manager@example.test"])
        message = smtp_server.send_message.call_args.args[0]
        self.assertNotIn("Cc", message)
        self.assertNotIn("Bcc", message)

        with self.session_factory() as session:
            audit = session.scalar(select(EmailAudit))
            execution = session.get(AgentExecution, result["execution_id"])
            self.assertEqual(audit.status, "SENT")
            self.assertEqual(audit.recipient, "manager@example.test")
            self.assertTrue(audit.model_generated)
            self.assertEqual(execution.email_result, "SENT")

    def test_ai_send_tool_reports_and_audits_smtp_failure(self) -> None:
        self._add_existing_employee()
        smtp_server = MagicMock()
        smtp = MagicMock()
        smtp.return_value.__enter__.return_value = smtp_server
        smtp_server.send_message.side_effect = RuntimeError("SMTP rejected")
        response = ollama_tool_response("send_manager_email", {})
        with patch.multiple(
            settings,
            EMAIL_ENABLED="true",
            PROJECT_MANAGER_EMAIL="manager@example.test",
            SMTP_HOST="smtp.example.test",
            SMTP_PORT="587",
            SMTP_USERNAME="sender@example.test",
            SMTP_PASSWORD="test-secret",
            EMAIL_FROM="sender@example.test",
        ), patch(
            "app.ai.ollama_client.httpx2.post",
            return_value=response,
        ), patch(
            "app.services.notification_service.smtplib.SMTP",
            smtp,
        ), patch(
            "app.services.notification_service.generate_manager_email_copy",
            return_value=ManagerEmailCopy(
                subject="License expiry review",
                introduction="Please review these verified license records.",
            ),
        ):
            with self.session_factory() as session:
                result = run_employee_agent(
                    session,
                    "Send the consolidated due-license email to the manager.",
                    confirmed=True,
                    allow_email_send=True,
                    today=TODAY,
                )

        self.assertEqual(result["report"]["TOOL EXECUTED"], "YES")
        self.assertEqual(result["report"]["EMAIL SENT"], "NO")
        self.assertEqual(result["report"]["FINAL VERIFICATION"], "FAILED")
        with self.session_factory() as session:
            audit = session.scalar(select(EmailAudit))
            execution = session.get(AgentExecution, result["execution_id"])
            self.assertEqual(audit.status, "FAILED")
            self.assertIsNotNone(audit.error_message)
            self.assertEqual(execution.email_result, "FAILED")
            self.assertEqual(execution.verification_status, "FAILED")

    def test_email_tool_rejects_ai_supplied_recipient_argument(self) -> None:
        response = ollama_tool_response(
            "send_manager_email",
            {"recipient": "employee@example.test"},
        )
        with patch(
            "app.ai.ollama_client.httpx2.post",
            return_value=response,
        ), self.session_factory() as session:
            result = run_employee_agent(
                session,
                "Send a license expiry email to this employee.",
                confirmed=True,
                allow_email_send=True,
                today=TODAY,
            )
        self.assertEqual(result["report"]["TOOL EXECUTED"], "NO")
        self.assertEqual(result["report"]["EMAIL SENT"], "NO")
        self.assertIn("invalid or ambiguous", result["response"])

    def test_model_connection_failure_is_reported_without_tool_execution(self) -> None:
        with patch(
            "app.ai.ollama_client.httpx2.post",
            side_effect=httpx2.ConnectError("private endpoint details"),
        ), self.session_factory() as session:
            result = run_employee_agent(
                session,
                "List employees.",
            )
        self.assertEqual(result["report"]["AI MODEL CALLED"], "NO")
        self.assertEqual(result["report"]["TOOL EXECUTED"], "NO")
        self.assertEqual(result["report"]["DATABASE UPDATED"], "NO")
        self.assertEqual(result["report"]["AI REQUEST ATTEMPTED"], "YES")
        self.assertEqual(result["report"]["AI HTTP RESPONSE RECEIVED"], "NO")
        self.assertEqual(result["report"]["AI MODEL COMPLETED"], "NO")
        self.assertNotIn("private endpoint details", result["response"])
        with self.session_factory() as session:
            audit = session.get(AgentExecution, result["execution_id"])
            self.assertEqual(audit.model_call_status, "failed")
            self.assertFalse(audit.model_called)

    def test_read_timeout_is_reported_without_tool_or_database_changes(self) -> None:
        with patch(
            "app.ai.ollama_client.httpx2.post",
            side_effect=httpx2.ReadTimeout("upstream delayed"),
        ), self.session_factory() as session:
            result = run_employee_agent(
                session,
                "Add employee EMP9000, name Timeout Example, department IT, "
                "license Example, start date 2026-12-01, end date 2026-12-31.",
            )

        self.assertEqual(result["model_call_status"], "read_timeout")
        self.assertEqual(result["ai_request_attempted"], True)
        self.assertEqual(result["ai_http_response_received"], False)
        self.assertEqual(result["ai_model_completed"], False)
        self.assertEqual(result["model_error_type"], "AIReadTimeoutError")
        self.assertIn("/api/chat", result["ollama_endpoint"])
        self.assertGreaterEqual(result["model_latency_ms"], 0)
        self.assertIsNone(result["tool_selected"])
        self.assertFalse(result["tool_executed"])
        self.assertEqual(result["report"]["AI REQUEST ATTEMPTED"], "YES")
        self.assertEqual(result["report"]["AI HTTP RESPONSE RECEIVED"], "NO")
        self.assertEqual(result["report"]["AI MODEL COMPLETED"], "NO")
        self.assertEqual(result["report"]["TOOL EXECUTED"], "NO")
        self.assertEqual(result["report"]["FINAL VERIFICATION"], "AI_FAILED")
        with self.session_factory() as session:
            audit = session.get(AgentExecution, result["execution_id"])
            self.assertEqual(audit.model_call_status, "read_timeout")
            self.assertIsNone(session.get(Employee, "EMP9000"))

    def test_invalid_model_response_is_recorded_without_tool_execution(self) -> None:
        response = MagicMock()
        response.raise_for_status.return_value = None
        response.json.return_value = {
            "model": "qwen3:1.7b",
            "done": True,
            "message": {
                "role": "assistant",
                "content": "I cannot select a valid operation.",
            },
        }
        with patch(
            "app.ai.ollama_client.httpx2.post",
            return_value=response,
        ), self.session_factory() as session:
            result = run_employee_agent(
                session,
                "Add employee EMP9000, name Invalid Response, department IT, "
                "license Example, start date 2026-12-01, end date 2026-12-31.",
            )

        self.assertEqual(result["model_call_status"], "no_tool_call")
        self.assertTrue(result["ai_request_attempted"])
        self.assertTrue(result["ai_http_response_received"])
        self.assertTrue(result["ai_model_completed"])
        self.assertEqual(result["actual_model_name"], "qwen3:1.7b")
        self.assertEqual(result["model_error_type"], "AIInvalidResponseError")
        self.assertEqual(result["model_response_status"], "NO_TOOL_CALL")
        self.assertEqual(
            result["model_response_text"],
            "I cannot select a valid operation.",
        )
        self.assertIn("instead of a tool call", result["model_response_reason"])
        self.assertEqual(
            result["response"],
            "I cannot select a valid operation.",
        )
        self.assertIsNone(result["tool_selected"])
        self.assertFalse(result["tool_executed"])
        self.assertEqual(result["report"]["AI HTTP RESPONSE RECEIVED"], "YES")
        self.assertEqual(result["report"]["AI MODEL COMPLETED"], "YES")
        self.assertEqual(result["report"]["TOOL EXECUTED"], "NO")
        with self.session_factory() as session:
            audit = session.get(AgentExecution, result["execution_id"])
            self.assertIn("I cannot select a valid operation.", audit.ai_response)
            self.assertIsNone(session.get(Employee, "EMP9000"))

    def test_multiple_model_tool_calls_fail_without_executing_any_tool(self) -> None:
        response = MagicMock()
        response.raise_for_status.return_value = None
        response.json.return_value = {
            "model": "qwen3:1.7b",
            "done": True,
            "message": {
                "role": "assistant",
                "content": "",
                "tool_calls": [
                    {"function": {"name": name, "arguments": {}}}
                    for name in (
                        "get_license_records",
                        "get_monthly_expiry_forecast",
                        "generate_manager_email",
                        "send_manager_email",
                    )
                ],
            },
        }
        with patch(
            "app.ai.ollama_client.httpx2.post",
            return_value=response,
        ), self.session_factory() as session:
            result = run_employee_agent(
                session,
                "Check licenses, forecast renewals, and prepare a manager email.",
            )

        self.assertEqual(result["model_response_status"], "MULTIPLE_TOOL_CALLS")
        self.assertEqual(result["model_error_type"], "AIInvalidResponseError")
        self.assertIn("returned 4 tool calls", result["model_response_reason"])
        self.assertIsNone(result["tool_selected"])
        self.assertFalse(result["tool_executed"])
        self.assertEqual(result["report"]["FINAL VERIFICATION"], "AI_FAILED")
        with self.session_factory() as session:
            self.assertEqual(session.scalars(select(License)).all(), [])


if __name__ == "__main__":
    unittest.main()
