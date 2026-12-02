from datetime import date, datetime, timezone
import unittest

from sqlalchemy import create_engine, event, inspect, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

from app.database.db import init_db, session_scope
from app.database.models import (
    AIAnalysis,
    AgentExecution,
    AgentEvent,
    AlertHistory,
    AppSetting,
    Base,
    License,
)


class DatabaseTests(unittest.TestCase):
    def setUp(self) -> None:
        self.engine = create_engine(
            "sqlite://",
            connect_args={"check_same_thread": False},
            poolclass=StaticPool,
        )

        @event.listens_for(self.engine, "connect")
        def enable_foreign_keys(connection: object, record: object) -> None:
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

    def _license(self, license_key: str = "ABCD-1234") -> License:
        return License(
            employee_id="employee-1",
            employee_name="Test Employee",
            license_name="Test License",
            license_key=license_key,
            start_date=date(2026, 1, 1),
            end_date=date(2027, 1, 1),
        )

    def test_license_key_is_normalized_and_unique_per_employee(self) -> None:
        with self.session_factory() as session:
            license_record = self._license("  AbCd-1234  ")
            session.add(license_record)
            session.commit()
            self.assertEqual(license_record.license_key, "abcd-1234")

            session.add(self._license("abcd-1234"))
            with self.assertRaises(IntegrityError):
                session.commit()
            session.rollback()

            other_employee = self._license("ABCD-1234")
            other_employee.employee_id = "employee-2"
            session.add(other_employee)
            session.commit()
            self.assertEqual(session.scalar(select(License).where(
                License.employee_id == "employee-2"
            )).license_key, "abcd-1234")

    def test_alert_history_prevents_duplicate_license_expiry_cycles(self) -> None:
        with self.session_factory() as session:
            license_record = self._license()
            session.add(license_record)
            session.flush()
            first_alert = AlertHistory(
                license_id=license_record.id,
                employee_id=license_record.employee_id,
                license_key=license_record.license_key,
                end_date=license_record.end_date,
                alert_date=date(2026, 12, 1),
                status="pending",
            )
            session.add(first_alert)
            session.commit()

            session.add(
                AlertHistory(
                    license_id=license_record.id,
                    employee_id=license_record.employee_id,
                    license_key=license_record.license_key,
                    end_date=license_record.end_date,
                    alert_date=date(2026, 12, 15),
                    status="pending",
                )
            )
            with self.assertRaises(IntegrityError):
                session.commit()
            session.rollback()

    def test_init_db_migrates_legacy_alert_cycles_without_losing_history(self) -> None:
        with self.session_factory() as session:
            license_record = self._license()
            session.add(license_record)
            session.commit()
            license_id = license_record.id

        with self.engine.begin() as connection:
            connection.exec_driver_sql("DROP TABLE alert_history")
            connection.exec_driver_sql(
                """
                CREATE TABLE alert_history (
                    id INTEGER PRIMARY KEY,
                    license_id INTEGER NOT NULL REFERENCES licenses(id) ON DELETE RESTRICT,
                    employee_id VARCHAR(128) NOT NULL,
                    license_key VARCHAR(255) NOT NULL,
                    end_date DATE NOT NULL,
                    alert_date DATE NOT NULL,
                    status VARCHAR(32) NOT NULL,
                    sent_at DATETIME,
                    error_message TEXT,
                    created_at DATETIME NOT NULL,
                    CONSTRAINT uq_alert_history_license_expiry_cycle
                        UNIQUE (license_id, end_date)
                )
                """
            )
            connection.exec_driver_sql(
                """
                INSERT INTO alert_history (
                    id, license_id, employee_id, license_key, end_date,
                    alert_date, status, sent_at, error_message, created_at
                ) VALUES (
                    17, ?, 'employee-1', 'abcd-1234', '2027-01-01',
                    '2026-12-02', 'SENT', '2026-11-01 12:00:00',
                    'legacy delivery detail', '2026-11-01 12:00:00'
                )
                """,
                (license_id,),
            )

        init_db(self.engine)
        init_db(self.engine)

        with self.session_factory() as session:
            history = session.get(AlertHistory, 17)
            self.assertEqual(history.status, "SENT")
            self.assertEqual(history.error_message, "legacy delivery detail")
            self.assertEqual(history.license_name_normalized, "test license")

        constraints = inspect(self.engine).get_unique_constraints("alert_history")
        self.assertIn(
            ["employee_id", "license_name_normalized", "end_date"],
            [constraint["column_names"] for constraint in constraints],
        )

    def test_init_db_adds_agent_call_status_to_legacy_execution_history(self) -> None:
        with self.engine.begin() as connection:
            connection.exec_driver_sql("DROP TABLE agent_executions")
            connection.exec_driver_sql(
                """
                CREATE TABLE agent_executions (
                    id INTEGER PRIMARY KEY,
                    user_input TEXT NOT NULL,
                    model_name VARCHAR(128) NOT NULL,
                    model_called BOOLEAN NOT NULL,
                    ai_response TEXT NOT NULL,
                    selected_tool VARCHAR(128),
                    tool_input_json TEXT,
                    tool_execution_result TEXT,
                    database_changes TEXT NOT NULL,
                    master_excel_changes TEXT NOT NULL,
                    email_result TEXT NOT NULL,
                    verification_status VARCHAR(32) NOT NULL,
                    started_at DATETIME NOT NULL,
                    finished_at DATETIME
                )
                """
            )
            connection.exec_driver_sql(
                """
                INSERT INTO agent_executions (
                    id, user_input, model_name, model_called, ai_response,
                    database_changes, master_excel_changes, email_result,
                    verification_status, started_at
                ) VALUES (
                    7, 'legacy request', 'qwen3:1.7b', 1, 'legacy response',
                    'none', 'none', 'not_requested', 'VERIFIED',
                    '2026-01-01 09:00:00'
                )
                """
            )

        init_db(self.engine)
        init_db(self.engine)

        with self.session_factory() as session:
            execution = session.get(AgentExecution, 7)
            self.assertIsNotNone(execution)
            self.assertEqual(execution.user_input, "legacy request")
            self.assertEqual(execution.ai_response, "legacy response")
            self.assertEqual(execution.model_call_status, "legacy")

    def test_all_tables_support_typed_dates_and_database_operations(self) -> None:
        with self.session_factory() as session:
            license_record = self._license()
            session.add(license_record)
            session.flush()
            session.add_all(
                [
                    AlertHistory(
                        license_id=license_record.id,
                        employee_id=license_record.employee_id,
                        license_key=license_record.license_key,
                        end_date=license_record.end_date,
                        alert_date=date(2026, 12, 1),
                        status="pending",
                    ),
                    AgentEvent(
                        agent_name="license_agent",
                        event_type="analysis_started",
                        message="Analysis started",
                        status="success",
                    ),
                    AIAnalysis(
                        license_id=license_record.id,
                        model_name="qwen3:8b",
                        prompt_version="v1",
                        analysis_text="Review renewal date.",
                    ),
                    AppSetting(setting_key="ollama_model", setting_value="qwen3:8b"),
                ]
            )
            session.commit()

            loaded_license = session.get(License, license_record.id)
            self.assertEqual(loaded_license.start_date, date(2026, 1, 1))
            self.assertIsInstance(loaded_license.start_date, date)
            self.assertIsInstance(loaded_license.created_at, datetime)
            self.assertEqual(loaded_license.created_at.tzinfo, timezone.utc)
            self.assertEqual(session.scalar(select(AgentEvent)).status, "success")
            self.assertEqual(session.scalar(select(AIAnalysis)).model_name, "qwen3:8b")
            self.assertEqual(session.scalar(select(AppSetting)).setting_value, "qwen3:8b")

    def test_session_scope_rolls_back_and_sensitive_settings_are_rejected(self) -> None:
        with self.assertRaises(RuntimeError):
            with session_scope(self.session_factory) as session:
                session.add(self._license())
                raise RuntimeError("abort transaction")

        with self.session_factory() as session:
            self.assertEqual(session.scalar(select(License)), None)
            with self.assertRaises(ValueError):
                AppSetting(setting_key="smtp_password", setting_value="must-not-persist")

    def test_date_columns_reject_strings_and_datetimes(self) -> None:
        with self.assertRaises(TypeError):
            self._license().start_date = "2026-01-01"
        with self.assertRaises(TypeError):
            self._license().end_date = datetime(2027, 1, 1, tzinfo=timezone.utc)


if __name__ == "__main__":
    unittest.main()
