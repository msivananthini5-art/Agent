import json
from datetime import date
import secrets
import unittest
from unittest.mock import Mock, patch

import httpx2
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, event, select
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

from app.ai.ollama_client import (
    AIConfigurationError,
    AIInvalidResponseError,
    AIServiceUnavailableError,
    AITimeoutError,
    ask_ai,
)
from app.ai.prompts import PROMPT_VERSION, REQUIRED_DISCLAIMER
from app.agent.reasoning_agent import analyse_license, validate_analysis
from app.api.ai import router as ai_router
from app.config import settings
from app.database.db import get_db, init_db
from app.database.models import AIAnalysis, AlertHistory, Base, License


def valid_analysis() -> dict[str, object]:
    return {
        "summary": "Python reports that this license is due for review.",
        "risk_level": "MEDIUM",
        "risk_reasons": ["The deterministic alert date is today."],
        "recommendations": ["Review renewal requirements with the license owner."],
        "missing_information": [],
        "confidence": 0.85,
        "disclaimer": REQUIRED_DISCLAIMER,
    }


def mocked_ollama_response(content: str) -> Mock:
    response = Mock()
    response.raise_for_status.return_value = None
    response.json.return_value = {"message": {"content": content}}
    return response


class AnalysisValidationTests(unittest.TestCase):
    def test_valid_json_response_is_accepted(self) -> None:
        analysis = validate_analysis(json.dumps(valid_analysis()))

        self.assertEqual(analysis, valid_analysis())

    def test_all_required_schema_fields_are_present(self) -> None:
        analysis = validate_analysis(json.dumps(valid_analysis()))

        self.assertEqual(
            set(analysis),
            {
                "summary",
                "risk_level",
                "risk_reasons",
                "recommendations",
                "missing_information",
                "confidence",
                "disclaimer",
            },
        )

    def test_invalid_risk_level_is_rejected(self) -> None:
        analysis = valid_analysis()
        analysis["risk_level"] = "CRITICAL"

        with self.assertRaises(AIInvalidResponseError):
            validate_analysis(json.dumps(analysis))

    def test_confidence_outside_range_is_rejected(self) -> None:
        for confidence in (-0.01, 1.01, True, float("nan")):
            with self.subTest(confidence=confidence):
                analysis = valid_analysis()
                analysis["confidence"] = confidence
                with self.assertRaises(AIInvalidResponseError):
                    validate_analysis(json.dumps(analysis))

    def test_missing_required_field_is_rejected(self) -> None:
        analysis = valid_analysis()
        del analysis["recommendations"]

        with self.assertRaises(AIInvalidResponseError):
            validate_analysis(json.dumps(analysis))

    def test_malformed_json_is_rejected(self) -> None:
        with self.assertRaises(AIInvalidResponseError):
            validate_analysis("{not-json")

    def test_unexpected_fields_and_oversized_values_are_rejected(self) -> None:
        unexpected = valid_analysis()
        unexpected["extra"] = "value"
        oversized_summary = valid_analysis()
        oversized_summary["summary"] = "x" * 501
        too_many_reasons = valid_analysis()
        too_many_reasons["risk_reasons"] = ["reason"] * 6

        for analysis in (unexpected, oversized_summary, too_many_reasons):
            with self.subTest(analysis=analysis):
                with self.assertRaises(AIInvalidResponseError):
                    validate_analysis(json.dumps(analysis))

    def test_duplicate_json_keys_are_rejected(self) -> None:
        content = json.dumps(valid_analysis())
        duplicate_summary = content[:-1] + ',"summary":"duplicate"}'

        with self.assertRaises(AIInvalidResponseError):
            validate_analysis(duplicate_summary)


class OllamaClientTests(unittest.TestCase):
    def test_request_uses_configured_ollama_json_chat(self) -> None:
        raw_output = json.dumps(valid_analysis())
        with patch(
            "app.ai.ollama_client.httpx2.post",
            return_value=mocked_ollama_response(raw_output),
        ) as post:
            result = analyse_license(
                {
                    "license_name": "Example License",
                    "status": "DUE",
                    "end_date": "2026-12-27",
                }
            )

        self.assertEqual(result, valid_analysis())
        args, kwargs = post.call_args
        self.assertEqual(args[0], f"{settings.OLLAMA_BASE_URL}/api/chat")
        self.assertEqual(kwargs["json"]["model"], settings.OLLAMA_MODEL)
        self.assertIs(kwargs["json"]["stream"], False)
        self.assertEqual(kwargs["json"]["format"], "json")
        self.assertEqual(kwargs["timeout"].connect, settings.OLLAMA_CONNECT_TIMEOUT_SECONDS)
        self.assertEqual(kwargs["timeout"].read, settings.OLLAMA_READ_TIMEOUT_SECONDS)
        self.assertEqual(kwargs["timeout"].write, settings.OLLAMA_WRITE_TIMEOUT_SECONDS)
        self.assertEqual(kwargs["timeout"].pool, settings.OLLAMA_POOL_TIMEOUT_SECONDS)

    def test_connection_failure_is_distinguished(self) -> None:
        with patch(
            "app.ai.ollama_client.httpx2.post",
            side_effect=httpx2.ConnectError("connection refused"),
        ):
            with self.assertRaises(AIServiceUnavailableError):
                ask_ai("prompt")

    def test_timeout_is_distinguished(self) -> None:
        with patch(
            "app.ai.ollama_client.httpx2.post",
            side_effect=httpx2.ReadTimeout("timed out"),
        ):
            with self.assertRaises(AITimeoutError):
                ask_ai("prompt")

    def test_malformed_ollama_http_response_is_rejected(self) -> None:
        response = Mock()
        response.raise_for_status.return_value = None
        response.json.side_effect = ValueError("invalid upstream JSON")
        with patch("app.ai.ollama_client.httpx2.post", return_value=response):
            with self.assertRaises(AIInvalidResponseError):
                ask_ai("prompt")

    def test_invalid_configuration_is_distinguished(self) -> None:
        with patch.object(settings, "AI_PROVIDER", "unsupported"):
            with self.assertRaises(AIConfigurationError):
                ask_ai("prompt")


class AIAnalysisAPITests(unittest.TestCase):
    def setUp(self) -> None:
        self.previous_api_token = settings.LICENSEIQ_API_TOKEN
        self.api_token = secrets.token_urlsafe(48)
        settings.LICENSEIQ_API_TOKEN = self.api_token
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
        )
        self.app = FastAPI()
        self.app.include_router(ai_router)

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
        settings.LICENSEIQ_API_TOKEN = self.previous_api_token

    def _create_license(self, license_key: str = "SECRET-LICENSE-KEY") -> License:
        with self.session_factory() as session:
            license_record = License(
                employee_id="employee-1",
                employee_name="Example Employee",
                license_name="Example License",
                license_key=license_key,
                start_date=date(2026, 1, 1),
                end_date=date(2026, 2, 1),
            )
            session.add(license_record)
            session.commit()
            session.refresh(license_record)
            return license_record

    def test_license_not_found_returns_404_without_calling_ollama(self) -> None:
        with patch("app.ai.ollama_client.httpx2.post") as post:
            response = self.client.post("/api/ai/analyze/404")

        self.assertEqual(response.status_code, 404)
        post.assert_not_called()

    def test_successful_analysis_is_persisted_and_does_not_change_license(self) -> None:
        license_record = self._create_license()
        with (
            patch("app.api.ai.get_today", return_value=date(2026, 1, 1)),
            patch(
                "app.ai.ollama_client.httpx2.post",
                return_value=mocked_ollama_response(json.dumps(valid_analysis())),
            ) as post,
        ):
            response = self.client.post(
                f"/api/ai/analyze/{license_record.id}"
            )

        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertTrue(body["success"])
        self.assertEqual(body["license_id"], license_record.id)
        self.assertEqual(body["model"], settings.OLLAMA_MODEL)
        self.assertEqual(body["analysis"], valid_analysis())

        request_payload = post.call_args.kwargs["json"]
        user_content = request_payload["messages"][1]["content"]
        self.assertNotIn(license_record.license_key, user_content)
        self.assertIn('"status":"UPCOMING"', user_content)
        self.assertIn('"alert_date":"2026-01-02"', user_content)
        self.assertEqual(post.call_count, 1)

        with self.session_factory() as session:
            saved_license = session.get(License, license_record.id)
            analysis_record = session.scalar(select(AIAnalysis))
            self.assertEqual(saved_license.end_date, date(2026, 2, 1))
            self.assertEqual(analysis_record.license_id, license_record.id)
            self.assertEqual(analysis_record.model_name, settings.OLLAMA_MODEL)
            self.assertEqual(analysis_record.prompt_version, PROMPT_VERSION)
            self.assertEqual(
                json.loads(analysis_record.analysis_text),
                valid_analysis(),
            )
            self.assertIsNone(session.scalar(select(AlertHistory)))

    def test_invalid_analysis_returns_502_and_is_not_persisted(self) -> None:
        license_record = self._create_license()
        invalid = valid_analysis()
        invalid["risk_level"] = "CRITICAL"
        with patch(
            "app.ai.ollama_client.httpx2.post",
            return_value=mocked_ollama_response(json.dumps(invalid)),
        ):
            response = self.client.post(
                f"/api/ai/analyze/{license_record.id}"
            )

        self.assertEqual(response.status_code, 502)
        self.assertEqual(response.json()["detail"], "AI analysis service returned an invalid response.")
        with self.session_factory() as session:
            self.assertIsNone(session.scalar(select(AIAnalysis)))
            self.assertEqual(
                session.get(License, license_record.id).end_date,
                date(2026, 2, 1),
            )

    def test_connection_failure_returns_503_and_does_not_log_license_key(self) -> None:
        license_record = self._create_license()
        with (
            patch(
                "app.ai.ollama_client.httpx2.post",
                side_effect=httpx2.ConnectError(
                    f"connection failed for {license_record.license_key}"
                ),
            ) as post,
            self.assertLogs("app.ai.ollama_client", level="ERROR") as captured,
        ):
            response = self.client.post(
                f"/api/ai/analyze/{license_record.id}"
            )

        self.assertEqual(response.status_code, 503)
        self.assertNotIn(license_record.license_key, "\n".join(captured.output))
        request_payload = post.call_args.kwargs["json"]
        self.assertNotIn(
            license_record.license_key,
            json.dumps(request_payload),
        )
        with self.session_factory() as session:
            self.assertIsNone(session.scalar(select(AIAnalysis)))

    def test_ollama_timeout_returns_504(self) -> None:
        license_record = self._create_license()
        with patch(
            "app.ai.ollama_client.httpx2.post",
            side_effect=httpx2.ReadTimeout("timed out"),
        ):
            response = self.client.post(
                f"/api/ai/analyze/{license_record.id}"
            )

        self.assertEqual(response.status_code, 504)
        with self.session_factory() as session:
            self.assertIsNone(session.scalar(select(AIAnalysis)))

    def test_configuration_error_returns_safe_500(self) -> None:
        license_record = self._create_license()
        with patch.object(settings, "AI_ENABLED", "false"):
            response = self.client.post(
                f"/api/ai/analyze/{license_record.id}"
            )

        self.assertEqual(response.status_code, 500)
        self.assertEqual(
            response.json()["detail"],
            "AI analysis is not configured correctly.",
        )
        with self.session_factory() as session:
            self.assertIsNone(session.scalar(select(AIAnalysis)))

    def test_unexpected_error_returns_generic_500_without_details(self) -> None:
        license_record = self._create_license()
        with patch(
            "app.api.ai.analyse_license",
            side_effect=RuntimeError("internal detail must not be exposed"),
        ):
            response = self.client.post(
                f"/api/ai/analyze/{license_record.id}"
            )

        self.assertEqual(response.status_code, 500)
        self.assertEqual(
            response.json()["detail"],
            "AI analysis failed unexpectedly.",
        )


if __name__ == "__main__":
    unittest.main()
