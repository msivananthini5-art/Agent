from datetime import date, timedelta
from io import BytesIO
import secrets
import tempfile
import unittest
from unittest.mock import patch

from fastapi import FastAPI
from fastapi.testclient import TestClient
from openpyxl import Workbook
from sqlalchemy import create_engine, event, select
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

from app.ai.ollama_client import AIServiceUnavailableError
from app.api.agent_control import router as agent_control_router
from app.api.ai import router as ai_router
from app.api.auth import router as auth_router
from app.api.dashboard import router as dashboard_router
from app.api.history import router as history_router
from app.api.licenses import router as licenses_router
from app.api.upload import router as upload_router
from app.config import settings
from app.database.db import get_db, init_db
from app.database.models import AlertHistory, Base, License


TODAY = date(2026, 11, 27)


def build_workbook() -> bytes:
    workbook = Workbook()
    worksheet = workbook.active
    worksheet.append(
        [
            "Employee ID",
            "Employee Name",
            "License Name",
            "License Key",
            "Start Date",
            "End Date",
        ]
    )
    worksheet.append(
        [
            "employee-e2e",
            "Example Employee",
            "Example Product",
            "e2e-license-key",
            date(2026, 1, 1),
            TODAY + timedelta(days=30),
        ]
    )
    worksheet.append(
        [
            "employee-invalid",
            "",
            "Invalid Product",
            "invalid-key",
            date(2026, 1, 1),
            TODAY + timedelta(days=30),
        ]
    )
    output = BytesIO()
    workbook.save(output)
    workbook.close()
    return output.getvalue()


class PhaseEightEndToEndTests(unittest.TestCase):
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

    def test_upload_dashboard_agents_ollama_failure_and_renewal_flow(self) -> None:
        upload = self.client.post(
            "/api/licenses/upload",
            files={
                "file": (
                    "phase8.xlsx",
                    build_workbook(),
                    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                )
            },
        )
        self.assertEqual(upload.status_code, 200)
        self.assertEqual(upload.json()["inserted_rows"], 1)
        self.assertEqual(upload.json()["invalid_rows"], 1)

        with patch("app.api.dashboard.get_today", return_value=TODAY):
            dashboard = self.client.get("/api/dashboard/summary")
        self.assertEqual(dashboard.status_code, 200)
        self.assertEqual(dashboard.json()["total_licenses"], 1)
        self.assertEqual(dashboard.json()["due"], 1)

        with patch("app.api.licenses.get_today", return_value=TODAY):
            license_page = self.client.get(
                "/api/licenses?search=employee-e2e&status=DUE&page=1&page_size=5"
            )
        self.assertEqual(license_page.status_code, 200)
        self.assertEqual(license_page.json()["total"], 1)
        license_record = license_page.json()["items"][0]
        self.assertEqual(license_record["status"], "DUE")

        with patch(
            "app.api.ai.analyse_license",
            side_effect=AIServiceUnavailableError("private Ollama detail"),
        ):
            ai_response = self.client.post(
                f"/api/ai/analyze/{license_record['id']}"
            )
        self.assertEqual(ai_response.status_code, 503)
        self.assertEqual(
            ai_response.json()["detail"],
            "AI analysis service is unavailable.",
        )
        self.assertNotIn("private Ollama detail", ai_response.text)

        with patch("app.agent.orchestrator.get_today", return_value=TODAY), patch(
            "app.agent.analysis_agent.analyse_license",
            side_effect=AIServiceUnavailableError("private Ollama detail"),
        ):
            agent_run = self.client.post("/api/agents/run")
        self.assertEqual(agent_run.status_code, 200)
        self.assertEqual(agent_run.json()["status"], "partial")
        self.assertEqual(agent_run.json()["results"][0]["status"], "DUE")

        history_before_renewal = self.client.get("/api/alerts/history")
        self.assertEqual(history_before_renewal.status_code, 200)
        self.assertEqual(history_before_renewal.json()["total"], 1)
        self.assertEqual(history_before_renewal.json()["items"][0]["status"], "DUE")

        renewed_end_date = TODAY + timedelta(days=60)
        with patch("app.api.licenses.get_today", return_value=TODAY):
            renewal = self.client.put(
                f"/api/licenses/{license_record['id']}",
                json={"end_date": renewed_end_date.isoformat()},
            )
        self.assertEqual(renewal.status_code, 200)
        self.assertEqual(renewal.json()["status"], "UPCOMING")

        history_after_renewal = self.client.get("/api/alerts/history")
        self.assertEqual(history_after_renewal.status_code, 200)
        history_items = history_after_renewal.json()["items"]
        self.assertEqual(history_after_renewal.json()["total"], 2)
        self.assertEqual(
            {item["end_date"] for item in history_items},
            {
                (TODAY + timedelta(days=30)).isoformat(),
                renewed_end_date.isoformat(),
            },
        )

        with self.session_factory() as session:
            records = session.scalars(select(License)).all()
            cycles = session.scalars(select(AlertHistory)).all()
            self.assertEqual(len(records), 1)
            self.assertEqual(len(cycles), 2)

