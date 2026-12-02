from datetime import date, timedelta
import unittest
from unittest.mock import patch

from sqlalchemy import create_engine, event, select
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

from app.ai.ollama_client import (
    AIInvalidResponseError,
    AIServiceUnavailableError,
    AITimeoutError,
)
from app.agent.orchestrator import run_orchestrator
from app.agent.license_agent import process_license_record
from app.database.db import init_db
from app.database.models import AgentEvent, AlertHistory, Base, License


TODAY = date(2026, 11, 27)
ADVISORY_ANALYSIS = {
    "summary": "Python reports that this license is due for review.",
    "risk_level": "MEDIUM",
    "risk_reasons": ["The deterministic alert date is today."],
    "recommendations": ["Review renewal requirements."],
    "missing_information": [],
    "confidence": 0.8,
    "disclaimer": (
        "AI-generated advisory analysis. Deterministic LicenseIQ rules remain authoritative."
    ),
}


class OrchestratorTests(unittest.TestCase):
    def setUp(self) -> None:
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

    def tearDown(self) -> None:
        Base.metadata.drop_all(self.engine)
        self.engine.dispose()

    def _add_license(self, employee_id: str, end_date: date) -> License:
        license_record = License(
            employee_id=employee_id,
            employee_name=f"Employee {employee_id}",
            license_name=f"License {employee_id}",
            license_key=f"private-key-{employee_id}",
            start_date=date(2026, 1, 1),
            end_date=end_date,
        )
        with self.session_factory() as session:
            session.add(license_record)
            session.commit()
            session.refresh(license_record)
        return license_record

    def test_orchestrator_coordinates_deterministic_and_advisory_agents(self) -> None:
        license_record = self._add_license(
            "due-today",
            TODAY + timedelta(days=30),
        )

        with self.session_factory() as session:
            with patch(
                "app.agent.analysis_agent.analyse_license",
                return_value=ADVISORY_ANALYSIS,
            ) as reasoning:
                results = run_orchestrator(
                    session=session,
                    today_provider=lambda: TODAY,
                )
            session.commit()

            self.assertEqual(len(results), 1)
            result = results[0]
            self.assertEqual(result["status"], "DUE")
            self.assertEqual(result["alert_date"], TODAY)
            self.assertEqual(result["analysis_status"], "success")
            self.assertEqual(result["ai_analysis"], ADVISORY_ANALYSIS)

            ai_facts = reasoning.call_args.args[0]
            self.assertEqual(ai_facts["status"], "DUE")
            self.assertEqual(ai_facts["alert_date"], TODAY.isoformat())
            self.assertNotIn("employee_id", ai_facts)
            self.assertNotIn("license_key", ai_facts)

            event_names = set(
                session.scalars(select(AgentEvent.agent_name)).all()
            )
            self.assertEqual(
                event_names,
                {
                    "monitor_agent",
                    "date_agent",
                    "decision_agent",
                    "reasoning_agent",
                    "analysis_agent",
                    "orchestrator",
                },
            )
            self.assertEqual(
                session.scalar(
                    select(AlertHistory).where(
                        AlertHistory.license_id == license_record.id
                    )
                ).status,
                "DUE",
            )

    def test_ai_failures_do_not_prevent_deterministic_results_or_other_analyses(self) -> None:
        due_license = self._add_license(
            "due",
            TODAY + timedelta(days=30),
        )
        upcoming_license = self._add_license(
            "upcoming",
            TODAY + timedelta(days=31),
        )

        with self.session_factory() as session:
            with patch(
                "app.agent.analysis_agent.analyse_license",
                side_effect=[
                    AIServiceUnavailableError("unavailable"),
                    ADVISORY_ANALYSIS,
                ],
            ):
                results = run_orchestrator(
                    session=session,
                    today_provider=lambda: TODAY,
                )
            session.commit()

            by_id = {result["license_id"]: result for result in results}
            self.assertEqual(by_id[due_license.id]["status"], "DUE")
            self.assertIsNone(by_id[due_license.id]["ai_analysis"])
            self.assertEqual(
                by_id[due_license.id]["analysis_error"],
                "unavailable",
            )
            self.assertEqual(by_id[upcoming_license.id]["status"], "UPCOMING")
            self.assertEqual(
                by_id[upcoming_license.id]["ai_analysis"],
                ADVISORY_ANALYSIS,
            )
            histories = session.scalars(select(AlertHistory)).all()
            self.assertEqual(len(histories), 2)

            reasoning_event = session.scalar(
                select(AgentEvent).where(
                    AgentEvent.agent_name == "reasoning_agent"
                )
            )
            self.assertEqual(reasoning_event.status, "partial")

    def test_timeout_is_recorded_as_a_per_license_analysis_failure(self) -> None:
        self._add_license("timeout", TODAY + timedelta(days=30))

        with self.session_factory() as session:
            with patch(
                "app.agent.analysis_agent.analyse_license",
                side_effect=AITimeoutError("timed out"),
            ):
                result = run_orchestrator(
                    session=session,
                    today_provider=lambda: TODAY,
                )[0]
            session.commit()

            self.assertEqual(result["status"], "DUE")
            self.assertIsNone(result["ai_analysis"])
            self.assertEqual(result["analysis_error"], "timeout")
            self.assertEqual(len(session.scalars(select(AlertHistory)).all()), 1)

    def test_invalid_ai_response_does_not_change_deterministic_status(self) -> None:
        self._add_license("invalid-response", TODAY + timedelta(days=30))

        with self.session_factory() as session:
            with patch(
                "app.agent.analysis_agent.analyse_license",
                side_effect=AIInvalidResponseError("invalid response"),
            ):
                result = run_orchestrator(
                    session=session,
                    today_provider=lambda: TODAY,
                )[0]
            session.commit()

            self.assertEqual(result["status"], "DUE")
            self.assertEqual(result["analysis_status"], "failed")
            self.assertEqual(result["analysis_error"], "invalid_response")
            self.assertEqual(len(session.scalars(select(AlertHistory)).all()), 1)

    def test_deterministic_failure_rolls_back_one_record_and_continues(self) -> None:
        failed_license = self._add_license(
            "deterministic-failure",
            TODAY + timedelta(days=30),
        )
        successful_license = self._add_license(
            "deterministic-success",
            TODAY + timedelta(days=31),
        )

        def fail_after_recording(
            session: Session,
            record: dict[str, object],
            today: date,
        ) -> dict[str, object]:
            result = process_license_record(session, record, today)
            if record["id"] == failed_license.id:
                raise ValueError("simulated per-license failure")
            return result

        with self.session_factory() as session:
            with patch(
                "app.agent.orchestrator.process_license_record",
                side_effect=fail_after_recording,
            ), patch(
                "app.agent.analysis_agent.analyse_license",
                return_value=ADVISORY_ANALYSIS,
            ) as reasoning:
                results = run_orchestrator(
                    session=session,
                    today_provider=lambda: TODAY,
                )
            session.commit()

            by_id = {result["license_id"]: result for result in results}
            self.assertIsNone(by_id[failed_license.id]["status"])
            self.assertEqual(
                by_id[failed_license.id]["analysis_error"],
                "deterministic_error",
            )
            self.assertEqual(by_id[successful_license.id]["status"], "UPCOMING")
            self.assertEqual(reasoning.call_count, 1)

            histories = session.scalars(select(AlertHistory)).all()
            self.assertEqual(len(histories), 1)
            self.assertEqual(histories[0].license_id, successful_license.id)
            self.assertEqual(
                session.scalar(
                    select(AgentEvent).where(AgentEvent.agent_name == "orchestrator")
                ).status,
                "partial",
            )
            analysis_event = session.scalar(
                select(AgentEvent).where(AgentEvent.agent_name == "analysis_agent")
            )
            self.assertEqual(analysis_event.status, "success")
            self.assertIn("Prepared 1 structured analysis results", analysis_event.message)

    def test_empty_database_skips_reasoning_and_returns_empty_results(self) -> None:
        with self.session_factory() as session:
            with patch("app.agent.analysis_agent.analyse_license") as reasoning:
                results = run_orchestrator(
                    session=session,
                    today_provider=lambda: TODAY,
                )
            session.commit()

            self.assertEqual(results, [])
            reasoning.assert_not_called()
            skipped_events = session.scalars(
                select(AgentEvent).where(
                    AgentEvent.status == "skipped"
                )
            ).all()
            self.assertEqual(
                {event.agent_name for event in skipped_events},
                {"reasoning_agent", "analysis_agent"},
            )

    def test_repeated_orchestration_does_not_duplicate_alert_history(self) -> None:
        license_record = self._add_license(
            "repeat",
            TODAY + timedelta(days=30),
        )

        with self.session_factory() as session:
            with patch(
                "app.agent.analysis_agent.analyse_license",
                return_value=ADVISORY_ANALYSIS,
            ):
                run_orchestrator(session=session, today_provider=lambda: TODAY)
                run_orchestrator(session=session, today_provider=lambda: TODAY)
            session.commit()

            histories = session.scalars(
                select(AlertHistory).where(
                    AlertHistory.license_id == license_record.id
                )
            ).all()
            self.assertEqual(len(histories), 1)


if __name__ == "__main__":
    unittest.main()
