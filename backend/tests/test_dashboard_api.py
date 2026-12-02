from datetime import date, datetime, timedelta, timezone
from io import BytesIO
import sqlite3
import secrets
import smtplib
import json
import tempfile
import unittest
from unittest.mock import MagicMock, patch

from fastapi import FastAPI
from fastapi.testclient import TestClient
from openpyxl import Workbook, load_workbook
from sqlalchemy import create_engine, event, select
from sqlalchemy.exc import OperationalError, SQLAlchemyError
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

from app.api.agent_control import router as agent_control_router
from app.api.ai import router as ai_router
from app.api.auth import router as auth_router
from app.api.dashboard import router as dashboard_router
from app.api.employees import router as employees_router
from app.api.employee_agent import router as employee_agent_router
from app.api.history import router as history_router
from app.api.licenses import router as licenses_router
from app.api.master_excel import router as master_excel_router
from app.api.upload import router as upload_router
from app.database.db import get_db, init_db
from app.database.models import AgentEvent, AlertHistory, Base, License
from app.config import settings
from app.main import app as application


TODAY = date(2026, 11, 27)
ADVISORY_ANALYSIS = {
    "summary": "The deterministic status is due for review.",
    "risk_level": "MEDIUM",
    "risk_reasons": ["The Python-computed alert date is today."],
    "recommendations": ["Review renewal requirements."],
    "missing_information": [],
    "confidence": 0.8,
    "disclaimer": (
        "AI-generated advisory analysis. Deterministic LicenseIQ rules remain authoritative."
    ),
}


class DashboardAPITests(unittest.TestCase):
    def setUp(self) -> None:
        self.previous_api_token = settings.LICENSEIQ_API_TOKEN
        self.api_token = secrets.token_urlsafe(48)
        settings.LICENSEIQ_API_TOKEN = self.api_token
        self.engine = create_engine(
            "sqlite://",
            connect_args={"check_same_thread": False},
            poolclass=StaticPool,
        )
        self.master_temp_dir = tempfile.TemporaryDirectory()

        @event.listens_for(self.engine, "connect")
        def enable_foreign_keys(connection: object, _: object) -> None:
            connection.execute("PRAGMA foreign_keys=ON")

        init_db(self.engine)
        self.session_factory = sessionmaker(
            bind=self.engine,
            autoflush=False,
            expire_on_commit=False,
            class_=Session,
            info={
                "master_workbook_path": (
                    f"{self.master_temp_dir.name}\\LicenseIQ_Master.xlsx"
                )
            },
        )
        self.app = FastAPI()
        for router in (
            auth_router,
            ai_router,
            licenses_router,
            employees_router,
            employee_agent_router,
            master_excel_router,
            dashboard_router,
            history_router,
            agent_control_router,
            upload_router,
        ):
            self.app.include_router(router)

        def override_get_db():
            with self.session_factory() as session:
                yield session

        self.app.dependency_overrides[get_db] = override_get_db
        self.client = TestClient(self.app)
        self.client.headers.update({"Authorization": f"Bearer {self.api_token}"})

    def tearDown(self) -> None:
        self.client.close()
        Base.metadata.drop_all(self.engine)
        self.engine.dispose()
        self.master_temp_dir.cleanup()
        settings.LICENSEIQ_API_TOKEN = self.previous_api_token

    def _add_license(
        self,
        employee_id: str,
        end_date: date,
        *,
        active: bool = True,
    ) -> License:
        record = License(
            employee_id=employee_id,
            employee_name=f"Employee {employee_id}",
            license_name=f"Product {employee_id}",
            license_key=f"private-key-{employee_id}",
            start_date=date(2026, 1, 1),
            end_date=end_date,
            active=active,
        )
        with self.session_factory() as session:
            session.add(record)
            session.commit()
            session.refresh(record)
        return record

    def test_license_list_is_paginated_and_does_not_expose_license_keys(self) -> None:
        first = self._add_license("first", TODAY + timedelta(days=31))
        second = self._add_license("second", TODAY + timedelta(days=30))

        with patch("app.api.licenses.get_today", return_value=TODAY):
            response = self.client.get("/api/licenses?page=2&page_size=1")

        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertEqual(payload["total"], 2)
        self.assertEqual(payload["page"], 2)
        self.assertEqual([item["id"] for item in payload["items"]], [second.id])
        self.assertEqual(payload["items"][0]["status"], "DUE")
        self.assertNotIn("license_key", payload["items"][0])
        self.assertNotEqual(first.id, second.id)

    def test_license_list_rejects_invalid_pagination(self) -> None:
        response = self.client.get("/api/licenses?page=0&page_size=101")

        self.assertEqual(response.status_code, 422)

    def test_license_search_and_status_filter_are_applied_before_pagination(self) -> None:
        self._add_license("search-due", TODAY + timedelta(days=30))
        self._add_license("search-upcoming", TODAY + timedelta(days=40))
        self._add_license("other-due", TODAY + timedelta(days=30))

        with patch("app.api.licenses.get_today", return_value=TODAY):
            response = self.client.get(
                "/api/licenses?search=search&status=DUE&page=1&page_size=10"
            )

        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertEqual(payload["total"], 1)
        self.assertEqual(payload["items"][0]["employee_id"], "search-due")
        self.assertEqual(payload["items"][0]["status"], "DUE")

    def test_create_license_saves_to_sqlite_and_returns_computed_status(self) -> None:
        payload = {
            "employee_id": "new-employee",
            "employee_name": "New Employee",
            "license_name": "Office Suite",
            "license_key": "  Office   365  ",
            "start_date": (TODAY - timedelta(days=1)).isoformat(),
            "end_date": (TODAY + timedelta(days=30)).isoformat(),
        }

        with patch("app.api.licenses.get_today", return_value=TODAY):
            response = self.client.post("/api/licenses", json=payload)

        self.assertEqual(response.status_code, 201)
        result = response.json()
        self.assertEqual(result["employee_id"], "new-employee")
        self.assertEqual(result["status"], "DUE")
        self.assertEqual(result["alert_date"], TODAY.isoformat())
        self.assertNotIn("license_key", result)

        with self.session_factory() as session:
            saved = session.scalar(
                select(License).where(License.employee_id == "new-employee")
            )

        self.assertIsNotNone(saved)
        self.assertEqual(saved.license_key, "office 365")
        self.assertEqual(saved.end_date, TODAY + timedelta(days=30))

    def test_employee_api_supports_multiple_licenses_and_master_download(self) -> None:
        response = self.client.post(
            "/api/employees",
            json={
                "employee_id": "multi-license",
                "employee_name": "Avery Example",
                "department": "Engineering",
                "licenses": [
                    {
                        "license_name": "License A",
                        "start_date": "2026-01-01",
                        "end_date": "2027-01-01",
                    },
                    {
                        "license_name": "License B",
                        "start_date": "2026-01-01",
                        "end_date": "2027-02-01",
                    },
                ],
            },
        )
        self.assertEqual(response.status_code, 201)
        self.assertEqual(len(response.json()["licenses"]), 2)

        downloaded = self.client.get("/api/master-excel")
        self.assertEqual(downloaded.status_code, 200)
        workbook = load_workbook(BytesIO(downloaded.content), read_only=True)
        try:
            self.assertIn("Master", workbook.sheetnames)
            self.assertIn("Renewal History", workbook.sheetnames)
            rows = list(workbook["Master"].iter_rows(values_only=True))
            self.assertEqual(len(rows), 3)
            self.assertEqual(rows[1][0], "multi-license")
            self.assertEqual(rows[2][0], "multi-license")
        finally:
            workbook.close()

        employee_list = self.client.get("/api/employees")
        self.assertEqual(employee_list.status_code, 200)
        self.assertEqual(employee_list.json()[0]["department"], "Engineering")
        employee_changes = self.client.get(
            "/api/employees/multi-license/change-history"
        )
        self.assertEqual(employee_changes.status_code, 200)
        self.assertGreaterEqual(len(employee_changes.json()), 3)
        department_change = next(
            item
            for item in employee_changes.json()
            if item["entity_type"] == "employee"
            and "department" in item["changes"]
        )
        self.assertEqual(
            department_change["changes"]["department"],
            {"old": None, "new": "Engineering"},
        )
        self.assertEqual(department_change["source"], "manual_api")
        change_feed = self.client.get("/api/master-excel/change-history")
        self.assertEqual(change_feed.status_code, 200)
        self.assertEqual(len(change_feed.json()), len(employee_changes.json()))
        self.assertEqual(
            self.client.get("/api/master-excel/import-history").json(),
            [],
        )

    def test_agent_api_records_real_model_tool_call_and_history(self) -> None:
        model_response = MagicMock()
        model_response.raise_for_status.return_value = None
        model_response.json.return_value = {
            "model": "qwen3:1.7b",
            "done": True,
            "message": {
                "role": "assistant",
                "content": "",
                "tool_calls": [
                    {
                        "function": {
                            "name": "list_employees",
                            "arguments": {},
                        }
                    }
                ],
            }
        }
        with patch.multiple(
            settings,
            AI_ENABLED="true",
            AI_PROVIDER="ollama",
            AI_TIMEOUT_SECONDS="10",
            OLLAMA_READ_TIMEOUT_SECONDS=10,
            OLLAMA_BASE_URL="http://localhost:11434",
            OLLAMA_MODEL="qwen3:1.7b",
        ), patch(
            "app.ai.ollama_client.httpx2.post",
            return_value=model_response,
        ) as model_call:
            response = self.client.post(
                "/api/agent/execute",
                json={"user_input": "List employees."},
            )

        self.assertEqual(response.status_code, 200)
        result = response.json()
        self.assertEqual(result["report"]["AI MODEL CALLED"], "YES")
        self.assertEqual(result["report"]["TOOL EXECUTED"], "YES")
        self.assertEqual(result["report"]["FINAL VERIFICATION"], "VERIFIED")
        self.assertEqual(model_call.call_count, 1)
        self.assertEqual(model_call.call_args.kwargs["json"]["model"], "qwen3:1.7b")

        history = self.client.get("/api/agent/history")
        self.assertEqual(history.status_code, 200)
        self.assertEqual(history.json()[0]["selected_tool"], "list_employees")
        self.assertTrue(history.json()[0]["model_called"])

    def test_read_only_agent_mode_rejects_unoffered_write_tool(self) -> None:
        model_response = MagicMock()
        model_response.raise_for_status.return_value = None
        model_response.json.return_value = {
            "model": "qwen3:1.7b",
            "done": True,
            "message": {
                "role": "assistant",
                "content": "",
                "tool_calls": [
                    {
                        "function": {
                            "name": "add_employee",
                            "arguments": {
                                "employee_id": "READONLY-BLOCKED",
                                "employee_name": "Must Not Be Created",
                                "licenses": [
                                    {
                                        "license_name": "Test License",
                                        "license_key": "test-key",
                                        "start_date": "2026-01-01",
                                        "end_date": "2026-12-31",
                                    }
                                ],
                            },
                        }
                    }
                ],
            },
        }
        with patch.multiple(
            settings,
            AI_ENABLED="true",
            AI_PROVIDER="ollama",
            AI_TIMEOUT_SECONDS="10",
            OLLAMA_READ_TIMEOUT_SECONDS=10,
            OLLAMA_BASE_URL="http://localhost:11434",
            OLLAMA_MODEL="qwen3:1.7b",
        ), patch(
            "app.ai.ollama_client.httpx2.post",
            return_value=model_response,
        ) as model_call:
            response = self.client.post(
                "/api/agent/execute",
                json={
                    "user_input": "Show the employee directory.",
                    "mode": "read_only",
                    "read_only_tool": "employees",
                    "confirmed": True,
                    "allow_email_send": True,
                },
            )

        self.assertEqual(response.status_code, 200)
        result = response.json()
        self.assertFalse(result["tool_executed"])
        self.assertEqual(result["report"]["FINAL VERIFICATION"], "TOOL_NOT_ALLOWED")
        offered_tools = {
            item["function"]["name"]
            for item in model_call.call_args.kwargs["json"]["tools"]
        }
        self.assertIn("list_employees", offered_tools)
        self.assertNotIn("add_employee", offered_tools)
        self.assertNotIn("send_manager_email", offered_tools)
        self.assertEqual(self.client.get("/api/employees").json(), [])
        self.assertEqual(self.client.get("/api/licenses").json()["total"], 0)

    def test_read_only_agent_mode_executes_approved_employee_query(self) -> None:
        model_response = MagicMock()
        model_response.raise_for_status.return_value = None
        model_response.json.return_value = {
            "model": "qwen3:1.7b",
            "done": True,
            "message": {
                "role": "assistant",
                "content": "",
                "tool_calls": [
                    {
                        "function": {
                            "name": "list_employees",
                            "arguments": {},
                        }
                    }
                ],
            },
        }
        with patch.multiple(
            settings,
            AI_ENABLED="true",
            AI_PROVIDER="ollama",
            AI_TIMEOUT_SECONDS="10",
            OLLAMA_READ_TIMEOUT_SECONDS=10,
            OLLAMA_BASE_URL="http://localhost:11434",
            OLLAMA_MODEL="qwen3:1.7b",
        ), patch(
            "app.ai.ollama_client.httpx2.post",
            return_value=model_response,
        ) as model_call:
            response = self.client.post(
                "/api/agent/execute",
                json={
                    "user_input": "List employees.",
                    "mode": "read_only",
                    "read_only_tool": "employees",
                },
            )

        self.assertEqual(response.status_code, 200)
        result = response.json()
        self.assertTrue(result["tool_executed"])
        self.assertEqual(result["tool_selected"], "list_employees")
        self.assertEqual(result["report"]["FINAL VERIFICATION"], "VERIFIED")
        self.assertEqual(result["result"], {"employees": [], "count": 0})
        offered_tools = {
            item["function"]["name"]
            for item in model_call.call_args.kwargs["json"]["tools"]
        }
        self.assertEqual(
            offered_tools,
            {"list_employees", "ask_clarification", "reject_request"},
        )

    def test_agent_database_failure_is_logged_without_exposing_error_details(
        self,
    ) -> None:
        with patch(
            "app.api.employee_agent.run_employee_agent",
            side_effect=OperationalError(
                "SELECT user_input FROM agent_executions WHERE user_input = ?",
                {"user_input": "sensitive database detail"},
                sqlite3.OperationalError("database is locked"),
            ),
        ):
            with self.assertLogs("app.api.employee_agent", level="ERROR") as logs:
                response = self.client.post(
                    "/api/agent/execute",
                    json={"user_input": "List employees."},
                )

        self.assertEqual(response.status_code, 500)
        self.assertEqual(
            response.json(),
            {"detail": "The agent execution could not be recorded."},
        )
        self.assertIn("OperationalError: database is locked", logs.output[0])
        self.assertNotIn("sensitive database detail", logs.output[0])
        self.assertNotIn("SELECT", logs.output[0])

    def test_excel_preview_mode_rejects_import_tool(self) -> None:
        workbook = Workbook()
        sheet = workbook.active
        sheet.append(
            [
                "Employee ID",
                "Employee Name",
                "License Name",
                "License Key",
                "Start Date",
                "End Date",
            ]
        )
        sheet.append(
            [
                "PREVIEW-ONLY",
                "Preview Employee",
                "Preview License",
                "preview-key",
                date(2026, 1, 1),
                date(2027, 1, 1),
            ]
        )
        content = BytesIO()
        workbook.save(content)
        model_response = MagicMock()
        model_response.raise_for_status.return_value = None
        model_response.json.return_value = {
            "model": "qwen3:1.7b",
            "done": True,
            "message": {
                "role": "assistant",
                "content": "",
                "tool_calls": [
                    {
                        "function": {
                            "name": "import_employee_excel",
                            "arguments": {},
                        }
                    }
                ],
            },
        }
        with patch.multiple(
            settings,
            AI_ENABLED="true",
            AI_PROVIDER="ollama",
            AI_TIMEOUT_SECONDS="10",
            OLLAMA_READ_TIMEOUT_SECONDS=10,
            OLLAMA_BASE_URL="http://localhost:11434",
            OLLAMA_MODEL="qwen3:1.7b",
        ), patch(
            "app.ai.ollama_client.httpx2.post",
            return_value=model_response,
        ) as model_call:
            response = self.client.post(
                "/api/agent/execute-with-excel",
                data={
                    "user_input": "Preview and validate this workbook without importing.",
                    "preview_only": "true",
                    "confirmed": "true",
                    "allow_email_send": "true",
                },
                files={
                    "file": (
                        "preview.xlsx",
                        content.getvalue(),
                        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    )
                },
            )

        self.assertEqual(response.status_code, 200)
        result = response.json()
        self.assertFalse(result["tool_executed"])
        self.assertEqual(result["report"]["FINAL VERIFICATION"], "TOOL_NOT_ALLOWED")
        offered_tools = {
            item["function"]["name"]
            for item in model_call.call_args.kwargs["json"]["tools"]
        }
        self.assertIn("preview_employee_excel_mapping", offered_tools)
        self.assertNotIn("import_employee_excel", offered_tools)
        self.assertEqual(self.client.get("/api/licenses").json()["total"], 0)

    def test_excel_preview_mode_returns_validation_without_importing(self) -> None:
        workbook = Workbook()
        sheet = workbook.active
        sheet.append(
            [
                "Employee ID",
                "Employee Name",
                "License Name",
                "License Key",
                "Start Date",
                "End Date",
            ]
        )
        sheet.append(
            [
                "PREVIEW-VALID",
                "Preview Employee",
                "Preview License",
                "preview-key",
                date(2026, 1, 1),
                date(2027, 1, 1),
            ]
        )
        content = BytesIO()
        workbook.save(content)
        model_response = MagicMock()
        model_response.raise_for_status.return_value = None
        model_response.json.return_value = {
            "model": "qwen3:1.7b",
            "done": True,
            "message": {
                "role": "assistant",
                "content": "",
                "tool_calls": [
                    {
                        "function": {
                            "name": "preview_employee_excel_mapping",
                            "arguments": {
                                "worksheet_name": "Sheet",
                                "employee_id_column": "Employee ID",
                                "employee_name_column": "Employee Name",
                                "department_column": None,
                                "license_identity_column": "License Name",
                                "license_identity_type": "license_name",
                                "start_date_column": "Start Date",
                                "end_date_column": "End Date",
                            },
                        }
                    }
                ],
            },
        }
        with patch.multiple(
            settings,
            AI_ENABLED="true",
            AI_PROVIDER="ollama",
            AI_TIMEOUT_SECONDS="10",
            OLLAMA_READ_TIMEOUT_SECONDS=10,
            OLLAMA_BASE_URL="http://localhost:11434",
            OLLAMA_MODEL="qwen3:1.7b",
        ), patch(
            "app.ai.ollama_client.httpx2.post",
            return_value=model_response,
        ) as model_call:
            response = self.client.post(
                "/api/agent/execute-with-excel",
                data={
                    "user_input": "Preview and validate this workbook without importing.",
                    "preview_only": "true",
                },
                files={
                    "file": (
                        "preview.xlsx",
                        content.getvalue(),
                        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    )
                },
            )

        self.assertEqual(response.status_code, 200)
        result = response.json()
        self.assertEqual(result["tool_selected"], "preview_employee_excel_mapping")
        self.assertTrue(result["tool_executed"])
        self.assertEqual(result["report"]["FINAL VERIFICATION"], "VERIFIED")
        self.assertTrue(result["result"]["valid"])
        self.assertEqual(result["result"]["valid_rows"], 1)
        self.assertEqual(self.client.get("/api/licenses").json()["total"], 0)
        self.assertEqual(self.client.get("/api/master-excel/import-history").json(), [])
        offered_tools = {
            item["function"]["name"]
            for item in model_call.call_args.kwargs["json"]["tools"]
        }
        self.assertEqual(
            offered_tools,
            {"preview_employee_excel_mapping", "ask_clarification", "reject_request"},
        )

    def test_create_license_rejects_normalized_duplicate_without_overwriting(self) -> None:
        payload = {
            "employee_id": "duplicate-employee",
            "employee_name": "Original Name",
            "license_name": "Original Product",
            "license_key": "Office 365",
            "start_date": date(2026, 1, 1).isoformat(),
            "end_date": (TODAY + timedelta(days=30)).isoformat(),
        }
        first_response = self.client.post("/api/licenses", json=payload)
        duplicate_payload = {
            **payload,
            "employee_name": "Changed Name",
            "license_name": "Changed Product",
            "license_key": "  OFFICE   365  ",
        }

        response = self.client.post("/api/licenses", json=duplicate_payload)

        self.assertEqual(first_response.status_code, 201)
        self.assertEqual(response.status_code, 409)
        self.assertIn("already exists", response.json()["detail"])
        with self.session_factory() as session:
            records = session.scalars(
                select(License).where(License.employee_id == "duplicate-employee")
            ).all()
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0].employee_name, "Original Name")

    def test_create_license_rejects_blank_fields_invalid_dates_and_reversed_range(self) -> None:
        valid_payload = {
            "employee_id": "invalid-create",
            "employee_name": "Employee",
            "license_name": "Product",
            "license_key": "key",
            "start_date": date(2026, 2, 1).isoformat(),
            "end_date": date(2026, 3, 1).isoformat(),
        }
        invalid_payloads = [
            {key: value for key, value in valid_payload.items() if key != "license_name"},
            {**valid_payload, "employee_name": "  "},
            {**valid_payload, "license_key": " \t "},
            {**valid_payload, "start_date": "not-a-date"},
            {
                **valid_payload,
                "start_date": date(2026, 4, 1).isoformat(),
                "end_date": date(2026, 3, 1).isoformat(),
            },
        ]

        for invalid_payload in invalid_payloads:
            with self.subTest(payload=invalid_payload):
                response = self.client.post("/api/licenses", json=invalid_payload)
                self.assertEqual(response.status_code, 422)

        with self.session_factory() as session:
            records = session.scalars(
                select(License).where(License.employee_id == "invalid-create")
            ).all()
        self.assertEqual(records, [])

    def test_license_detail_returns_404_for_missing_license(self) -> None:
        response = self.client.get("/api/licenses/999")

        self.assertEqual(response.status_code, 404)

    def test_license_renewal_preserves_old_cycle_and_creates_new_cycle(self) -> None:
        license_record = self._add_license("renewal", TODAY + timedelta(days=30))
        original_sent_at = datetime(2026, 11, 1, tzinfo=timezone.utc)
        with self.session_factory() as session:
            session.add(
                AlertHistory(
                    license_id=license_record.id,
                    employee_id=license_record.employee_id,
                    license_key=license_record.license_key,
                    end_date=license_record.end_date,
                    alert_date=TODAY,
                    status="SENT",
                    sent_at=original_sent_at,
                )
            )
            session.commit()

        new_end_date = TODAY + timedelta(days=60)
        with patch("app.api.licenses.get_today", return_value=TODAY):
            response = self.client.put(
                f"/api/licenses/{license_record.id}",
                json={"end_date": new_end_date.isoformat()},
            )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["end_date"], new_end_date.isoformat())
        with self.session_factory() as session:
            cycles = session.scalars(
                select(AlertHistory)
                .where(AlertHistory.license_id == license_record.id)
                .order_by(AlertHistory.end_date)
            ).all()
            self.assertEqual(len(cycles), 2)
            self.assertEqual(cycles[0].status, "SENT")
            self.assertEqual(cycles[0].sent_at, original_sent_at)
            self.assertEqual(cycles[1].end_date, new_end_date)
            self.assertEqual(cycles[1].alert_date, TODAY + timedelta(days=30))
            self.assertEqual(cycles[1].status, "UPCOMING")

    def test_license_update_rejects_business_rule_overrides_and_invalid_dates(self) -> None:
        license_record = self._add_license("invalid-renewal", TODAY + timedelta(days=30))

        extra_field = self.client.put(
            f"/api/licenses/{license_record.id}",
            json={"end_date": (TODAY + timedelta(days=60)).isoformat(), "active": False},
        )
        earlier_than_start = self.client.put(
            f"/api/licenses/{license_record.id}",
            json={"end_date": "2025-12-31"},
        )

        self.assertEqual(extra_field.status_code, 422)
        self.assertEqual(earlier_than_start.status_code, 422)

    def test_dashboard_counts_deterministic_statuses_for_active_records(self) -> None:
        self._add_license("upcoming", TODAY + timedelta(days=31))
        self._add_license("due", TODAY + timedelta(days=30))
        self._add_license("missed", TODAY + timedelta(days=20))
        self._add_license("expired", TODAY - timedelta(days=1))
        self._add_license("inactive", TODAY - timedelta(days=1), active=False)

        with patch("app.api.dashboard.get_today", return_value=TODAY):
            response = self.client.get("/api/dashboard")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.json(),
            {
                "total_licenses": 5,
                "active_licenses": 4,
                "upcoming": 1,
                "due": 1,
                "missed": 1,
                "expired": 1,
            },
        )

    def test_history_is_paginated_and_omits_keys_and_error_details(self) -> None:
        license_record = self._add_license("history", TODAY + timedelta(days=30))
        with self.session_factory() as session:
            session.add_all(
                [
                    AlertHistory(
                        license_id=license_record.id,
                        employee_id=license_record.employee_id,
                        license_key=license_record.license_key,
                        end_date=license_record.end_date,
                        alert_date=TODAY,
                        status="FAILED",
                        created_at=datetime(2026, 11, 26, tzinfo=timezone.utc),
                        error_message="private SMTP diagnostic",
                    ),
                    AlertHistory(
                        license_id=license_record.id,
                        employee_id=license_record.employee_id,
                        license_key=license_record.license_key,
                        end_date=license_record.end_date + timedelta(days=1),
                        alert_date=TODAY + timedelta(days=1),
                        status="UPCOMING",
                        created_at=datetime(2026, 11, 27, tzinfo=timezone.utc),
                    ),
                ]
            )
            session.commit()

        response = self.client.get("/api/history?page=1&page_size=1")

        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertEqual(payload["total"], 2)
        self.assertEqual(len(payload["items"]), 1)
        self.assertEqual(payload["items"][0]["status"], "UPCOMING")
        self.assertNotIn("license_key", payload["items"][0])
        self.assertNotIn("error_message", payload["items"][0])
        failed_page = self.client.get("/api/history?page=2&page_size=1").json()
        self.assertEqual(failed_page["items"][0]["status"], "FAILED")

    def test_agent_status_reports_latest_event_without_configuration_secrets(self) -> None:
        with self.session_factory() as session:
            session.add_all(
                [
                    AgentEvent(
                        agent_name="monitor_agent",
                        event_type="execution_succeeded",
                        message="Earlier run.",
                        status="success",
                    ),
                    AgentEvent(
                        agent_name="monitor_agent",
                        event_type="execution_partial",
                        message="Latest run.",
                        status="partial",
                    ),
                ]
            )
            session.commit()

        response = self.client.get("/api/agent/status")

        self.assertEqual(response.status_code, 200)
        payload = response.json()
        monitor = next(
            agent for agent in payload["agents"]
            if agent["agent_name"] == "monitor_agent"
        )
        self.assertEqual(monitor["last_status"], "partial")
        self.assertTrue(monitor["enabled"])
        self.assertNotIn("OLLAMA_BASE_URL", response.text)
        self.assertNotIn("SMTP", response.text)

    def test_scheduler_status_reports_live_state_and_last_run_metrics(self) -> None:
        started_at = datetime(2026, 11, 27, 9, 0, tzinfo=timezone.utc)
        next_run = datetime(2026, 11, 28, 3, 30, tzinfo=timezone.utc)
        with self.session_factory() as session:
            session.add(
                AgentEvent(
                    agent_name="scheduler",
                    event_type="daily_job_completed",
                    message=json.dumps(
                        {
                            "started_at": started_at.isoformat(),
                            "status": "success",
                            "checked": 12,
                            "due": 2,
                            "sent": 1,
                            "failed": 0,
                            "upcoming": 5,
                            "expired": 1,
                        }
                    ),
                    status="success",
                )
            )
            session.commit()

        with patch(
            "app.api.agent_control.is_scheduler_running",
            return_value=True,
        ), patch(
            "app.api.agent_control.get_next_run_time",
            return_value=next_run,
        ), patch.multiple(
            settings,
            APP_TIMEZONE="Asia/Kolkata",
            ALERT_DAYS=30,
            SCHEDULE_HOUR=9,
            SCHEDULE_MINUTE=0,
            EMAIL_ENABLED="true",
        ):
            response = self.client.get("/api/agents/scheduler-status")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.json(),
            {
                "scheduler_status": "RUNNING",
                "next_execution_at": next_run.isoformat().replace("+00:00", "Z"),
                "timezone": "Asia/Kolkata",
                "schedule_time": "09:00",
                "alert_days": 30,
                "email_enabled": True,
                "last_execution_at": started_at.isoformat().replace("+00:00", "Z"),
                "last_execution_result": "success",
                "last_skipped_reason": None,
                "licenses_checked": 12,
                "licenses_due_today": 2,
                "emails_sent": 1,
                "failed_emails": 0,
                "upcoming_licenses": 5,
                "expired_licenses": 1,
            },
        )

    def test_scheduler_status_does_not_replace_run_metrics_with_duplicate_skip(self) -> None:
        with self.session_factory() as session:
            session.add_all(
                [
                    AgentEvent(
                        agent_name="scheduler",
                        event_type="startup_catch_up_completed",
                        message=json.dumps(
                            {
                                "started_at": "2026-11-27T09:10:00+05:30",
                                "status": "skipped",
                                "checked": 6,
                                "due": 1,
                                "sent": 0,
                                "failed": 0,
                                "upcoming": 2,
                                "expired": 1,
                            }
                        ),
                        status="skipped",
                    ),
                    AgentEvent(
                        agent_name="scheduler",
                        event_type="startup_catch_up_skipped",
                        message=json.dumps(
                            {
                                "started_at": "2026-11-27T10:00:00+05:30",
                                "status": "skipped",
                                "checked": 0,
                                "due": 0,
                                "skipped_reason": "Duplicate same-day catch-up.",
                            }
                        ),
                        status="skipped",
                    ),
                ]
            )
            session.commit()

        with patch("app.api.agent_control.is_scheduler_running", return_value=True), patch(
            "app.api.agent_control.get_next_run_time",
            return_value=None,
        ), patch.object(settings, "EMAIL_ENABLED", "false"):
            response = self.client.get("/api/agents/scheduler-status")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["last_execution_result"], "email_disabled")
        self.assertEqual(
            response.json()["last_skipped_reason"],
            "Duplicate same-day catch-up.",
        )
        self.assertEqual(response.json()["licenses_checked"], 6)
        self.assertEqual(response.json()["licenses_due_today"], 1)

    def test_agent_preview_is_read_only_and_never_sends_email(self) -> None:
        self._add_license("preview-upcoming", TODAY + timedelta(days=31))
        self._add_license("preview-due", TODAY + timedelta(days=30))
        self._add_license("preview-missed", TODAY + timedelta(days=20))
        self._add_license("preview-expired", TODAY - timedelta(days=1))

        with patch.object(settings, "EMAIL_ENABLED", "true"), patch(
            "app.api.agent_control.get_today",
            return_value=TODAY,
        ), patch(
            "app.services.notification_service.smtplib.SMTP"
        ) as smtp:
            response = self.client.post("/api/agents/preview")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.json(),
            {
                "checked": 4,
                "due_today": 1,
                "upcoming": 1,
                "missed": 1,
                "expired": 1,
            },
        )
        smtp.assert_not_called()
        with self.session_factory() as session:
            self.assertEqual(len(session.scalars(select(AlertHistory)).all()), 0)
            self.assertEqual(len(session.scalars(select(AgentEvent)).all()), 0)

    def test_diagnostic_run_reads_records_and_is_read_only(self) -> None:
        self._add_license("diagnostic-due", TODAY + timedelta(days=30))
        self._add_license("diagnostic-missed", TODAY + timedelta(days=20))

        with patch("app.api.agent_control.get_today", return_value=TODAY), patch.object(
            settings,
            "EMAIL_ENABLED",
            "false",
        ), patch(
            "app.services.notification_service.smtplib.SMTP"
        ) as smtp:
            response = self.client.post("/api/agent/diagnostics/run")

        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertEqual(payload["total_license_records"], 2)
        self.assertEqual(payload["active_license_records"], 2)
        self.assertEqual(payload["today"], TODAY.isoformat())
        self.assertEqual(payload["due_today_licenses"], 1)
        self.assertFalse(payload["email_enabled"])
        self.assertFalse(payload["email_would_be_sent"])
        due_record = next(item for item in payload["records"] if item["email_candidate"])
        self.assertEqual(due_record["employee_id"], "diagnostic-due")
        self.assertEqual(due_record["alert_date"], TODAY.isoformat())
        statuses = {item["employee_id"]: item["status"] for item in payload["records"]}
        self.assertEqual(statuses["diagnostic-missed"], "MISSED")
        smtp.assert_not_called()
        with self.session_factory() as session:
            self.assertEqual(len(session.scalars(select(AlertHistory)).all()), 0)
            self.assertEqual(len(session.scalars(select(AgentEvent)).all()), 0)

    def test_agent_diagnostics_reports_live_database_and_skip_reason(self) -> None:
        self._add_license("diagnostics", TODAY + timedelta(days=30))
        with self.session_factory() as session:
            session.add(
                AgentEvent(
                    agent_name="scheduler",
                    event_type="startup_catch_up_completed",
                    message=json.dumps(
                        {
                            "started_at": "2026-11-27T09:10:00+05:30",
                            "finished_at": "2026-11-27T09:10:02+05:30",
                            "status": "skipped",
                            "checked": 1,
                            "due": 1,
                            "skipped_reason": "Automated email is disabled.",
                        }
                    ),
                    status="skipped",
                )
            )
            session.add(
                AgentEvent(
                    agent_name="email_agent",
                    event_type="delivery_disabled",
                    message="Automated email is disabled.",
                    status="skipped",
                    created_at=datetime(2026, 11, 27, 3, 40, 1, tzinfo=timezone.utc),
                )
            )
            session.add(
                AgentEvent(
                    agent_name="scheduler",
                    event_type="startup_catch_up_skipped",
                    message=json.dumps(
                        {
                            "started_at": "2026-11-27T10:00:00+05:30",
                            "status": "skipped",
                            "checked": 0,
                            "due": 0,
                            "skipped_reason": "Duplicate same-day catch-up.",
                        }
                    ),
                    status="skipped",
                )
            )
            session.commit()

        with patch("app.api.agent_control.get_today", return_value=TODAY), patch(
            "app.api.agent_control.get_database_file_path",
            return_value="C:\\test\\licenseiq.db",
        ), patch("app.api.agent_control._smtp_settings", return_value=object()), patch(
            "app.api.agent_control.is_scheduler_running",
            return_value=True,
        ), patch.object(settings, "EMAIL_ENABLED", "true"):
            response = self.client.get("/api/agent/diagnostics")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["database_file_path"], "C:\\test\\licenseiq.db")
        self.assertEqual(response.json()["total_license_records"], 1)
        self.assertEqual(response.json()["active_license_records"], 1)
        self.assertEqual(response.json()["due_today_licenses"], 1)
        self.assertEqual(response.json()["last_execution_result"], "email_disabled")
        self.assertEqual(
            response.json()["last_skipped_reason"],
            "Duplicate same-day catch-up.",
        )
        self.assertTrue(response.json()["smtp_configured"])
        self.assertNotIn("SMTP_PASSWORD", response.text)

    def test_email_status_and_manual_test_do_not_run_automated_alerts(self) -> None:
        smtp = MagicMock()
        smtp.__enter__.return_value = smtp
        smtp.send_message.return_value = {}
        smtp_settings = {
            "EMAIL_ENABLED": "false",
            "SMTP_HOST": "smtp.example.com",
            "SMTP_PORT": "587",
            "SMTP_USERNAME": "sender@example.com",
            "SMTP_PASSWORD": "test-password-never-send",
            "EMAIL_FROM": "sender@example.com",
            "PROJECT_MANAGER_EMAIL": "manager@example.com",
        }

        with patch.multiple(settings, **smtp_settings), patch(
            "app.services.notification_service.smtplib.SMTP",
            return_value=smtp,
        ):
            before = self.client.get("/api/agent/email-status")
            response = self.client.post("/api/agent/test-email")
            after = self.client.get("/api/agent/email-status")

        self.assertEqual(before.status_code, 200)
        self.assertFalse(before.json()["email_enabled"])
        self.assertTrue(before.json()["smtp_configured"])
        self.assertEqual(before.json()["project_manager_recipient"], "m***@example.com")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["status"], "SENT")
        self.assertIn("accepted", response.json()["message"])
        self.assertEqual(after.json()["last_email_status"], "SENT")
        self.assertIsNotNone(after.json()["last_email_attempt_at"])
        self.assertEqual(
            smtp.send_message.call_args.kwargs["to_addrs"],
            ["manager@example.com"],
        )
        self.assertIsNone(smtp.send_message.call_args.args[0]["Cc"])
        self.assertIsNone(smtp.send_message.call_args.args[0]["Bcc"])
        with self.session_factory() as session:
            self.assertEqual(len(session.scalars(select(AlertHistory)).all()), 0)
            self.assertEqual(len(session.scalars(select(License)).all()), 0)

    def test_test_email_reports_sanitized_smtp_authentication_failure(self) -> None:
        smtp = MagicMock()
        smtp.__enter__.return_value = smtp
        smtp.login.side_effect = smtplib.SMTPAuthenticationError(
            535,
            b"invalid authentication; test-password-never-send",
        )
        smtp_settings = {
            "EMAIL_ENABLED": "false",
            "SMTP_HOST": "smtp.example.com",
            "SMTP_PORT": "587",
            "SMTP_USERNAME": "sender@example.com",
            "SMTP_PASSWORD": "test-password-never-send",
            "EMAIL_FROM": "sender@example.com",
            "PROJECT_MANAGER_EMAIL": "manager@example.com",
        }

        with patch.multiple(settings, **smtp_settings), patch(
            "app.services.notification_service.smtplib.SMTP",
            return_value=smtp,
        ):
            response = self.client.post("/api/agent/test-email")
            status = self.client.get("/api/agent/email-status")

        self.assertEqual(response.status_code, 502)
        self.assertIn("SMTPAuthenticationError", response.json()["detail"])
        self.assertNotIn("test-password-never-send", response.text)
        self.assertEqual(status.json()["last_email_status"], "FAILED")
        self.assertIn("invalid authentication", status.json()["smtp_error"])
        with self.session_factory() as session:
            self.assertEqual(len(session.scalars(select(AlertHistory)).all()), 0)

    def test_test_email_rejects_missing_recipient_without_smtp_connection(self) -> None:
        smtp_settings = {
            "EMAIL_ENABLED": "false",
            "SMTP_HOST": "smtp.example.com",
            "SMTP_PORT": "587",
            "SMTP_USERNAME": "sender@example.com",
            "SMTP_PASSWORD": "test-password-never-send",
            "EMAIL_FROM": "sender@example.com",
            "PROJECT_MANAGER_EMAIL": "",
        }

        with patch.multiple(settings, **smtp_settings), patch(
            "app.services.notification_service.smtplib.SMTP"
        ) as smtp:
            response = self.client.post("/api/agent/test-email")
            status = self.client.get("/api/agent/email-status")

        self.assertEqual(response.status_code, 503)
        self.assertIn("PROJECT_MANAGER_EMAIL", response.json()["detail"])
        self.assertFalse(status.json()["smtp_configured"])
        self.assertIsNone(status.json()["project_manager_recipient"])
        smtp.assert_not_called()

    def test_manual_agent_run_uses_orchestrator_and_persists_history(self) -> None:
        self._add_license("manual-run", TODAY + timedelta(days=30))

        with patch("app.agent.orchestrator.get_today", return_value=TODAY), patch(
            "app.agent.analysis_agent.analyse_license",
            return_value=ADVISORY_ANALYSIS,
        ):
            response = self.client.post("/api/agent/run")

        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertEqual(payload["status"], "success")
        self.assertEqual(payload["processed_count"], 1)
        self.assertEqual(payload["results"][0]["status"], "DUE")
        self.assertEqual(payload["results"][0]["alert_date"], TODAY.isoformat())
        with self.session_factory() as session:
            self.assertEqual(len(session.scalars(select(AlertHistory)).all()), 1)
            self.assertGreater(len(session.scalars(select(AgentEvent)).all()), 0)

    def test_phase_seven_endpoint_aliases_and_agent_event_history(self) -> None:
        license_record = self._add_license("phase-seven", TODAY + timedelta(days=30))
        with self.session_factory() as session:
            session.add(
                AgentEvent(
                    agent_name="monitor_agent",
                    event_type="execution_succeeded",
                    message="Loaded one active record.",
                    status="success",
                )
            )
            session.add(
                AlertHistory(
                    license_id=license_record.id,
                    employee_id=license_record.employee_id,
                    license_key=license_record.license_key,
                    end_date=license_record.end_date,
                    alert_date=TODAY,
                    status="DUE",
                )
            )
            session.commit()

        self.assertEqual(self.client.get("/api/dashboard/summary").status_code, 200)
        self.assertEqual(self.client.get("/api/agents/status").status_code, 200)
        event_page = self.client.get("/api/agents/events?page=1&page_size=1")
        self.assertEqual(event_page.status_code, 200)
        self.assertEqual(event_page.json()["total"], 1)
        self.assertEqual(event_page.json()["items"][0]["agent_name"], "monitor_agent")
        self.assertEqual(self.client.get("/api/alerts/history").status_code, 200)

    def test_agent_event_database_error_is_generic(self) -> None:
        with patch("app.api.agent_control.select", side_effect=SQLAlchemyError("private")):
            response = self.client.get("/api/agents/events")

        self.assertEqual(response.status_code, 500)
        self.assertEqual(response.json()["detail"], "Agent events could not be loaded.")
        self.assertNotIn("private", response.text)

    def test_protected_routes_reject_missing_or_invalid_tokens(self) -> None:
        license_record = self._add_license("protected", TODAY + timedelta(days=30))
        anonymous_client = TestClient(self.app)
        try:
            requests = [
                anonymous_client.get("/api/dashboard/summary"),
                anonymous_client.get("/api/licenses"),
                anonymous_client.get("/api/agents/status"),
                anonymous_client.get("/api/alerts/history"),
                anonymous_client.post("/api/agents/run"),
                anonymous_client.get("/api/agent/email-status"),
                anonymous_client.post("/api/agent/test-email"),
                anonymous_client.post("/api/licenses/upload"),
                anonymous_client.post(
                    "/api/licenses",
                    json={
                        "employee_id": "protected-create",
                        "employee_name": "Employee",
                        "license_name": "Product",
                        "license_key": "key",
                        "start_date": date(2026, 1, 1).isoformat(),
                        "end_date": date(2026, 2, 1).isoformat(),
                    },
                ),
                anonymous_client.get("/api/auth/me"),
                anonymous_client.put(
                    f"/api/licenses/{license_record.id}",
                    json={"end_date": (TODAY + timedelta(days=60)).isoformat()},
                ),
                anonymous_client.post("/api/ai/analyze/999"),
                anonymous_client.get(
                    "/api/dashboard/summary",
                    headers={"Authorization": "Bearer invalid-token"},
                ),
            ]
        finally:
            anonymous_client.close()

        self.assertTrue(all(response.status_code == 401 for response in requests))

    def test_valid_token_authenticates(self) -> None:
        response = self.client.get("/api/auth/me")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {"authenticated": True})

    def test_api_fails_closed_when_token_is_not_configured(self) -> None:
        with patch.object(settings, "LICENSEIQ_API_TOKEN", ""):
            response = self.client.get("/api/dashboard/summary")

        self.assertEqual(response.status_code, 503)

    def test_cors_preflight_allows_local_react_origin_and_put(self) -> None:
        client = TestClient(application)
        try:
            response = client.options(
                "/api/licenses/1",
                headers={
                    "Origin": "http://localhost:5173",
                    "Access-Control-Request-Method": "PUT",
                    "Access-Control-Request-Headers": "content-type",
                },
            )
        finally:
            client.close()

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.headers["access-control-allow-origin"],
            "http://localhost:5173",
        )
        self.assertIn("PUT", response.headers["access-control-allow-methods"])

    def test_fastapi_lifespan_starts_and_stops_scheduler(self) -> None:
        with patch("app.main.init_db"), patch(
            "app.main.start_scheduler"
        ) as start_scheduler, patch("app.main.stop_scheduler") as stop_scheduler:
            with TestClient(application) as client:
                self.assertEqual(client.get("/").status_code, 200)

        start_scheduler.assert_called_once_with()
        stop_scheduler.assert_called_once_with()


if __name__ == "__main__":
    unittest.main()
