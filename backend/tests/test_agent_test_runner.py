from datetime import date
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from openpyxl import load_workbook
from sqlalchemy import select

from app.agent.agent_test_runner import (
    _case1,
    _case2,
    _case7,
    _execute_confirmed_import_tool,
    _excel_content,
    _open_run,
    _read_report,
    _refresh_model_observations,
    get_latest_test_run,
    get_test_run,
    preview_excel_test,
    start_test_run,
)
from app.agent.employee_tools import (
    TOOL_BY_NAME,
    ToolContext,
    UploadedExcel,
    execute_tool,
    tool_arguments,
)
from app.config import settings
from app.database.db import get_database_file_path
from app.database.models import Employee, ImportHistory, License
from app.agent.agent_test_runner import _create_engine, _run_directory
from app.services.employee_management_service import add_employee_with_licenses
from app.services.excel_service import preview_license_workbook_mapping


class AgentTestRunnerSetupTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary_directory = tempfile.TemporaryDirectory()
        self.test_runs_directory = Path(self.temporary_directory.name) / "runs"
        self.runner_directory_patcher = patch(
            "app.agent.agent_test_runner.TEST_RUNS_DIR",
            self.test_runs_directory,
        )
        self.runner_directory_patcher.start()

    def tearDown(self) -> None:
        self.runner_directory_patcher.stop()
        self.temporary_directory.cleanup()

    def test_new_run_uses_separate_sqlite_and_master_workbook(self) -> None:
        report = start_test_run()
        run_directory = _run_directory(report["run_id"])
        database_path = run_directory / "licenseiq_test.sqlite"
        workbook_path = run_directory / "LicenseIQ_Test_Master.xlsx"

        self.assertTrue(database_path.is_file())
        self.assertTrue(workbook_path.is_file())
        self.assertNotEqual(
            database_path.resolve(),
            Path(get_database_file_path()).resolve(),
        )
        self.assertEqual(report["test_database"], database_path.name)
        self.assertEqual(report["test_master_excel"], workbook_path.name)
        self.assertEqual(report["test_clock"], "2026-11-30")
        self.assertEqual(len(report["tests"]), 7)
        self.assertTrue(
            all(
                item["final_result"] == "PENDING"
                and item["ai_model_called"] == "NO"
                for item in report["tests"].values()
            )
        )

        engine = _create_engine(database_path)
        try:
            with engine.connect() as connection:
                employees = connection.execute(
                    select(Employee.employee_id)
                ).scalars().all()
                license_count = connection.execute(
                    select(License.id)
                ).scalars().all()
            self.assertEqual(
                set(employees),
                {"EMP5003", "EMP5004", "EMP5005"},
            )
            self.assertEqual(len(license_count), 3)
            self.assertNotIn("EMP5001", employees)
        finally:
            engine.dispose()

        workbook = load_workbook(workbook_path, read_only=True, data_only=True)
        try:
            rows = list(workbook["Master"].iter_rows(values_only=True))
            self.assertEqual(len(rows), 4)
            self.assertIn("EMP5005", {row[0] for row in rows[1:]})
        finally:
            workbook.close()

        self.assertEqual(
            get_latest_test_run()["run_id"],
            report["run_id"],
        )
        self.assertEqual(
            get_test_run(report["run_id"])["run_id"],
            report["run_id"],
        )

    def test_no_model_request_is_reported_as_not_sent(self) -> None:
        case = {
            "model_calls": [],
            "executions": [],
        }

        _refresh_model_observations(case)

        self.assertEqual(case["ai_model_called"], "NO")
        self.assertEqual(case["model_request_status"], "NOT_SENT")
        self.assertEqual(case["model_response_status"], "NOT_RECEIVED")
        self.assertIsNone(case["tool_selected"])

    def test_model_identity_must_match_requested_configured_model(self) -> None:
        case = {
            "model_calls": [
                {
                    "http_status": 200,
                    "model_requested": "qwen3:1.7b",
                    "actual_model_name": "qwen3:1.7b",
                    "response_status": "JSON_RECEIVED",
                }
            ],
            "executions": [
                {
                    "model_called": True,
                    "selected_tool": "list_employees",
                }
            ],
        }
        with patch.object(settings, "OLLAMA_MODEL", "qwen3:1.7b"):
            _refresh_model_observations(case)
            self.assertTrue(case["model_name_verified"])

            case["model_calls"][0]["actual_model_name"] = "different-model"
            _refresh_model_observations(case)

        self.assertFalse(case["model_name_verified"])

    def test_completed_response_without_tool_selection_is_not_valid(self) -> None:
        case = {
            "model_calls": [
                {
                    "http_status": 200,
                    "http_response_received": True,
                    "model_completed": True,
                    "model_requested": "qwen3:1.7b",
                    "actual_model_name": "qwen3:1.7b",
                    "response_status": "JSON_RECEIVED",
                }
            ],
            "executions": [
                {
                    "model_called": True,
                    "selected_tool": None,
                }
            ],
        }

        _refresh_model_observations(case)

        self.assertEqual(case["ai_model_completed"], "YES")
        self.assertEqual(case["model_response_status"], "INVALID_OR_INCOMPLETE")
        self.assertIsNone(case["tool_selected"])
        self.assertEqual(case["tool_executed"], "NO")

    def test_completed_plain_text_is_reported_as_no_tool_call_not_http_failure(self) -> None:
        case = {
            "model_calls": [
                {
                    "http_status": 200,
                    "http_response_received": True,
                    "model_completed": True,
                    "model_requested": "qwen3:1.7b",
                    "actual_model_name": "qwen3:1.7b",
                    "request_status": "HTTP_SUCCESS",
                    "response_status": "NO_TOOL_CALL",
                    "model_response_text": "Please provide the current expiry.",
                    "error_message": "Model returned text instead of a tool call.",
                }
            ],
            "executions": [
                {
                    "model_called": True,
                    "selected_tool": None,
                }
            ],
        }

        _refresh_model_observations(case)

        self.assertEqual(case["model_request_status"], "HTTP_SUCCESS")
        self.assertEqual(case["model_completion_status"], "MODEL_COMPLETED")
        self.assertEqual(case["model_response_status"], "NO_TOOL_CALL")
        self.assertEqual(
            case["model_response_text"],
            "Please provide the current expiry.",
        )
        self.assertIsNone(case["ai_selected_tool"])
        self.assertEqual(case["tool_executed"], "NO")

    def test_content_generation_text_does_not_override_valid_tool_selection(self) -> None:
        case = {
            "model_calls": [
                {
                    "request_kind": "TOOL_SELECTION",
                    "http_status": 200,
                    "http_response_received": True,
                    "model_completed": True,
                    "model_requested": "qwen3:1.7b",
                    "actual_model_name": "qwen3:1.7b",
                    "request_status": "HTTP_SUCCESS",
                    "response_status": "JSON_RECEIVED",
                },
                {
                    "request_kind": "CONTENT_GENERATION",
                    "http_status": 200,
                    "http_response_received": True,
                    "model_completed": True,
                    "model_requested": "qwen3:1.7b",
                    "actual_model_name": "qwen3:1.7b",
                    "request_status": "HTTP_SUCCESS",
                    "response_status": "CONTENT_RECEIVED",
                    "model_response_text": '{"summary":"verified"}',
                },
            ],
            "executions": [
                {
                    "model_called": True,
                    "selected_tool": "get_monthly_expiry_forecast",
                }
            ],
        }

        _refresh_model_observations(case)

        self.assertEqual(case["model_request_status"], "HTTP_SUCCESS")
        self.assertEqual(case["model_completion_status"], "MODEL_COMPLETED")
        self.assertEqual(case["model_response_status"], "VALID")
        self.assertIsNone(case["model_response_reason"])

    def test_test7_stops_after_first_failed_model_selection(self) -> None:
        report = start_test_run()
        stored_report = _read_report(_run_directory(report["run_id"]))
        case = stored_report["tests"]["test7"]

        def fail_first_step(_context, case_data, _prompt, **_kwargs):
            case_data["executions"].append(
                {
                    "selected_tool": None,
                    "selection_source": None,
                    "orchestration_source": "TEST_RUNNER_DIRECTED_STEP_1",
                    "verification_status": "AI_FAILED",
                    "model_call_status": "multiple_tool_calls",
                }
            )
            return {
                "tool_selected": None,
                "tool_executed": False,
                "model_response_status": "MULTIPLE_TOOL_CALLS",
                "model_response_reason": "The model returned 4 tool calls.",
            }

        with patch(
            "app.agent.agent_test_runner._call_real_model",
            side_effect=fail_first_step,
        ) as model_call, _open_run(report["run_id"]) as context:
            result = _case7(context, stored_report, case)

        self.assertEqual(model_call.call_count, 1)
        failed_case = result["tests"]["test7"]
        self.assertEqual(failed_case["final_result"], "FAIL")
        self.assertTrue(
            failed_case["autonomous_planning_status"].startswith("FAILED")
        )
        self.assertEqual(
            failed_case["tool_execution_status"],
            "WORKFLOW STOPPED AT STEP 1; LATER STEPS NOT ATTEMPTED",
        )

    def test_test7_model_selects_each_next_tool_from_full_workflow_set(self) -> None:
        report = start_test_run()
        stored_report = _read_report(_run_directory(report["run_id"]))
        case = stored_report["tests"]["test7"]
        selected_tools = [
            "get_license_records",
            "get_monthly_expiry_forecast",
            "generate_manager_email",
        ]
        tool_results = [
            {
                "count": 3,
                "records": [
                    {
                        "employee_id": "EMP5003",
                        "license_name": "Visio",
                        "end_date": "2027-01-15",
                    },
                    {
                        "employee_id": "EMP5004",
                        "license_name": "Zoom",
                        "end_date": "2027-02-15",
                    },
                    {
                        "employee_id": "EMP5005",
                        "license_name": "Project Tool",
                        "end_date": "2026-12-30",
                    },
                ],
            },
            {
                "as_of": "2026-11-30",
                "monthly_known_expiry_counts": [
                    {"month": "2026-12", "known_expiry_count": 1},
                    {"month": "2027-01", "known_expiry_count": 1},
                    {"month": "2027-02", "known_expiry_count": 1},
                ],
                "statistical_forecast_available": False,
                "ai_summary_status": "generated_and_validated",
            },
            {
                "generated": True,
                "due_count": 1,
                "recipient": "project.manager@licenseiq.test",
                "cc": [],
                "bcc": [],
                "records": [{"employee_id": "EMP5005"}],
            },
        ]
        calls = []

        def model_selects_next_tool(_context, case_data, prompt, **kwargs):
            index = len(calls)
            calls.append((prompt, kwargs))
            case_data["executions"].append(
                {
                    "selected_tool": selected_tools[index],
                    "selection_source": "AI model response",
                    "orchestration_source": kwargs["orchestration_source"],
                    "model_called": True,
                    "model_call_status": "called",
                    "verification_status": "VERIFIED",
                }
            )
            case_data["model_calls"].append(
                {
                    "http_status": 200,
                    "http_response_received": True,
                    "model_completed": True,
                    "model_requested": settings.OLLAMA_MODEL,
                    "actual_model_name": settings.OLLAMA_MODEL,
                    "request_kind": "TOOL_SELECTION",
                    "response_status": "JSON_RECEIVED",
                }
            )
            return {
                "tool_selected": selected_tools[index],
                "tool_executed": True,
                "result": tool_results[index],
            }

        with patch(
            "app.agent.agent_test_runner._call_real_model",
            side_effect=model_selects_next_tool,
        ), _open_run(report["run_id"]) as context:
            result = _case7(context, stored_report, case)

        test_result = result["tests"]["test7"]
        self.assertEqual(test_result["final_result"], "PASS")
        self.assertEqual(len(calls), 3)
        self.assertTrue(
            all(
                kwargs["allowed_tool_names"] == tuple(selected_tools)
                and kwargs["orchestration_source"] == "MODEL_ORCHESTRATED_WORKFLOW"
                for _, kwargs in calls
            )
        )
        self.assertIn("get_license_records", calls[1][0])
        self.assertIn("get_monthly_expiry_forecast", calls[2][0])
        self.assertIn("VERIFIED", test_result["autonomous_planning_status"])
        self.assertEqual(
            test_result["tool_execution_status"],
            "MODEL-SELECTED WORKFLOW VERIFIED; DRAFT PREPARED; NOT SENT",
        )

    def test_test1_reports_wrong_date_as_failed_instead_of_not_verified(self) -> None:
        report = start_test_run()
        stored_report = _read_report(_run_directory(report["run_id"]))
        case = stored_report["tests"]["test1"]

        def add_employee_with_wrong_start_date(context, _case, prompt):
            self.assertIn("2026-12-01", prompt)
            tool = TOOL_BY_NAME["add_employee"]
            arguments = tool_arguments(
                tool,
                {
                    "employee_id": "EMP5001",
                    "employee_name": "Arun Kumar",
                    "department": "IT",
                    "licenses": [
                        {
                            "license_name": "Microsoft 365",
                            "license_key": "Microsoft 365",
                            "start_date": "2026-01-12",
                            "end_date": "2026-12-31",
                        }
                    ],
                },
            )
            with context.session_factory() as session:
                execute_tool(
                    tool,
                    ToolContext(session=session, confirmed=True),
                    arguments,
                )
            return {"result": {"saved": True}}

        with _open_run(report["run_id"]) as context:
            with patch(
                "app.agent.agent_test_runner._call_real_model",
                side_effect=add_employee_with_wrong_start_date,
            ):
                result = _case1(context, stored_report, case)

        test_result = result["tests"]["test1"]
        self.assertEqual(test_result["sqlite_verification"], "FAILED")
        self.assertIn("start_date expected '2026-12-01', got '2026-01-12'", test_result["sqlite_verification_reason"])
        self.assertEqual(test_result["final_result"], "FAIL")

    def test_test2_retries_only_after_strict_tool_argument_rejection(self) -> None:
        report = start_test_run()
        stored_report = _read_report(_run_directory(report["run_id"]))
        case = stored_report["tests"]["test2"]
        calls = []

        def model_with_one_schema_retry(_context, _case, prompt, **_kwargs):
            calls.append(prompt)
            case["model_calls"].append(
                {
                    "http_status": 200,
                    "http_response_received": True,
                    "model_completed": True,
                    "model_requested": settings.OLLAMA_MODEL,
                    "actual_model_name": settings.OLLAMA_MODEL,
                    "response_status": "JSON_RECEIVED",
                }
            )
            case["executions"].append(
                {
                    "model_called": True,
                    "selected_tool": "add_employee",
                    "verification_status": (
                        "NOT_EXECUTED" if len(calls) == 1 else "DUPLICATE_REJECTED"
                    ),
                }
            )
            if len(calls) == 1:
                return {
                    "result": {
                        "error": "invalid_tool_arguments",
                        "error_details": [
                            {
                                "location": "departments",
                                "type": "extra_forbidden",
                            }
                        ],
                    }
                }
            return {"result": {"duplicate": True}}

        with _open_run(report["run_id"]) as context:
            with context.session_factory() as session:
                add_employee_with_licenses(
                    session,
                    employee_id="EMP5001",
                    employee_name="Arun Kumar",
                    department="IT",
                    licenses=[
                        {
                            "license_name": "Microsoft 365",
                            "license_key": "Microsoft 365",
                            "start_date": date(2026, 12, 1),
                            "end_date": date(2026, 12, 31),
                        }
                    ],
                    source="test_fixture",
                )
            with patch(
                "app.agent.agent_test_runner._call_real_model",
                side_effect=model_with_one_schema_retry,
            ):
                result = _case2(context, stored_report, case)

        test_result = result["tests"]["test2"]
        self.assertEqual(len(calls), 2)
        retry_log = next(
            log
            for log in test_result["logs"]
            if log["event"] == "duplicate_test_validation_retry"
        )
        self.assertIn("validator's error details", retry_log["message"])
        self.assertIn("single string, never departments", calls[1])
        self.assertEqual(test_result["final_result"], "PASS")

    def test_confirmed_test3_import_uses_approved_mapping_and_isolated_files(self) -> None:
        report = start_test_run()
        run_directory = _run_directory(report["run_id"])
        case = report["tests"]["test3"]
        content = _excel_content(
            [[
                "EMP5002",
                "Priya",
                "HR",
                "Power BI",
                "2026-12-01",
                "2026-12-31",
            ]]
        )
        preview = preview_license_workbook_mapping(
            "valid-alias-upload.xlsx",
            content,
            worksheet_name="Employee Upload",
            field_mapping={
                "employee_id": "Staff Code",
                "employee_name": "Employee",
                "department": "Team",
                "license_name": "Certificate",
                "start_date": "Valid From",
                "end_date": "Valid Until",
            },
        )
        self.assertTrue(preview["valid"])

        with _open_run(report["run_id"]) as context:
            result = _execute_confirmed_import_tool(
                context,
                case,
                UploadedExcel(
                    "valid-alias-upload.xlsx",
                    content,
                    field_mapping=preview["field_mapping"],
                    worksheet_name=preview["worksheet"],
                ),
            )

        self.assertEqual(result["result"]["inserted_rows"], 1)
        execution = case["executions"][-1]
        self.assertFalse(execution["model_called"])
        self.assertEqual(execution["selected_tool"], "import_employee_excel")
        self.assertEqual(
            execution["selection_source"],
            "EXPLICIT_PREVIEW_CONFIRMATION",
        )

        with _open_run(report["run_id"]) as context:
            self.assertEqual(
                context.database_path.resolve(),
                (run_directory / "licenseiq_test.sqlite").resolve(),
            )
            self.assertEqual(
                context.workbook_path.resolve(),
                (run_directory / "LicenseIQ_Test_Master.xlsx").resolve(),
            )
            with context.session_factory() as session:
                employee = session.get(Employee, "EMP5002")
                license_record = session.scalar(
                    select(License).where(License.employee_id == "EMP5002")
                )
                import_count = session.scalar(
                    select(ImportHistory.id)
                )
                self.assertEqual(employee.employee_name, "Priya")
                self.assertEqual(license_record.license_name, "Power BI")
                self.assertEqual(license_record.start_date.isoformat(), "2026-12-01")
                self.assertEqual(license_record.end_date.isoformat(), "2026-12-31")
                self.assertIsNotNone(import_count)

    def test_test3_preview_restricts_model_to_mapping_tool(self) -> None:
        report = start_test_run()
        calls = []
        valid_preview = {
            "worksheet": "Employee Upload",
            "field_mapping": {
                "employee_id": "Staff Code",
                "employee_name": "Employee",
                "department": "Team",
                "license_name": "Certificate",
                "start_date": "Valid From",
                "end_date": "Valid Until",
            },
            "mapping": [{"source": "Staff Code", "target": "Employee ID"}],
            "unmapped_columns": [],
            "required_fields_missing": [],
            "valid": True,
            "valid_rows": 1,
            "invalid_rows": 0,
        }
        invalid_date_preview = {
            "valid": False,
            "invalid_rows": 1,
            "row_errors": [{"messages": ["End Date: invalid date"]}],
        }
        missing_name_preview = {
            "valid": False,
            "invalid_rows": 1,
            "row_errors": [{"messages": ["Employee Name: missing value"]}],
        }

        def preview_with_mapping_tool(_context, case, prompt, **kwargs):
            calls.append((prompt, kwargs))
            index = len(calls) - 1
            preview = (
                valid_preview,
                invalid_date_preview,
                missing_name_preview,
            )[index]
            case["executions"].append(
                {
                    "selected_tool": "preview_employee_excel_mapping",
                    "model_called": True,
                    "verification_status": "VERIFIED" if index == 0 else "INPUT_INVALID",
                }
            )
            case["model_calls"].append(
                {
                    "http_status": 200,
                    "http_response_received": True,
                    "model_completed": True,
                    "model_requested": settings.OLLAMA_MODEL,
                    "actual_model_name": settings.OLLAMA_MODEL,
                    "request_kind": "TOOL_SELECTION",
                    "response_status": "JSON_RECEIVED",
                }
            )
            return {
                "report": {
                    "AI MODEL CALLED": "YES",
                    "TOOL EXECUTED": "YES",
                },
                "result": preview,
            }

        with patch(
            "app.agent.agent_test_runner._call_real_model",
            side_effect=preview_with_mapping_tool,
        ):
            result = preview_excel_test(report["run_id"])

        self.assertEqual(len(calls), 3)
        self.assertTrue(
            all(
                kwargs["allowed_tool_names"] == ("preview_employee_excel_mapping",)
                for _, kwargs in calls
            )
        )
        self.assertTrue(
            all("Preview" in prompt for prompt, _ in calls)
        )
        self.assertTrue(
            all("license_identity_type" in prompt for prompt, _ in calls)
        )
        self.assertEqual(result["tests"]["test3"]["status"], "AWAITING_IMPORT")


if __name__ == "__main__":
    unittest.main()
