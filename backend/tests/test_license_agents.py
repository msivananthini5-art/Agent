from datetime import date, datetime, timedelta, timezone
import unittest
from unittest.mock import patch

from sqlalchemy import create_engine, event, select, text
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

from app.agent.date_agent import calculate_alert_date, get_today
from app.agent.license_agent import run_license_agent
from app.agent.monitor_agent import MonitoringError, get_license_records
from app.config import settings
from app.database.db import init_db
from app.database.models import AlertHistory, Base, License


TODAY = date(2026, 11, 27)


class LicenseAgentTests(unittest.TestCase):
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

    def _add_license(
        self,
        employee_id: str,
        end_date: date,
        *,
        active: bool = True,
    ) -> License:
        license_record = License(
            employee_id=employee_id,
            employee_name=f"Employee {employee_id}",
            license_name=f"License {employee_id}",
            license_key=f"key-{employee_id}",
            start_date=date(2025, 1, 1),
            end_date=end_date,
            active=active,
        )
        with self.session_factory() as session:
            session.add(license_record)
            session.commit()
            session.refresh(license_record)
        return license_record

    def _run(self) -> list[dict[str, object]]:
        with self.session_factory() as session:
            results = run_license_agent(
                session,
                today_provider=lambda: TODAY,
            )
            session.commit()
            return results

    def test_upcoming_license_is_reported(self) -> None:
        self._add_license("upcoming", TODAY + timedelta(days=31))

        result = self._run()[0]

        self.assertEqual(result["status"], "UPCOMING")
        self.assertEqual(result["alert_date"], TODAY + timedelta(days=1))

    def test_due_today_license_is_reported(self) -> None:
        self._add_license("due", TODAY + timedelta(days=30))

        result = self._run()[0]

        self.assertEqual(result["status"], "DUE")
        self.assertEqual(result["alert_date"], TODAY)

    def test_missed_alert_is_reported_when_license_is_not_expired(self) -> None:
        self._add_license("missed", TODAY + timedelta(days=29))

        result = self._run()[0]

        self.assertEqual(result["status"], "MISSED")
        self.assertEqual(result["alert_date"], TODAY - timedelta(days=1))

    def test_expired_license_is_reported(self) -> None:
        self._add_license("expired", TODAY - timedelta(days=1))

        result = self._run()[0]

        self.assertEqual(result["status"], "EXPIRED")

    def test_expiry_exactly_30_days_away_has_alert_date_today(self) -> None:
        self._add_license("thirty-days", TODAY + timedelta(days=30))

        result = self._run()[0]

        self.assertEqual(result["end_date"], TODAY + timedelta(days=30))
        self.assertEqual(result["alert_date"], TODAY)
        self.assertEqual(result["status"], "DUE")

    def test_alert_date_uses_loaded_alert_days_setting(self) -> None:
        end_date = date(2026, 12, 31)

        with patch.object(settings, "ALERT_DAYS", 45):
            alert_date = calculate_alert_date(end_date)

        self.assertEqual(alert_date, date(2026, 11, 16))

    def test_renewal_creates_a_new_alert_cycle(self) -> None:
        license_record = self._add_license("renewed", TODAY + timedelta(days=30))
        self._run()

        with self.session_factory() as session:
            saved_license = session.get(License, license_record.id)
            saved_license.end_date = TODAY + timedelta(days=60)
            session.commit()

        result = self._run()[0]

        self.assertEqual(result["status"], "UPCOMING")
        with self.session_factory() as session:
            history = session.scalars(
                select(AlertHistory)
                .where(AlertHistory.license_id == license_record.id)
                .order_by(AlertHistory.end_date)
            ).all()
            self.assertEqual(len(history), 2)
            self.assertEqual(history[0].end_date, TODAY + timedelta(days=30))
            self.assertEqual(history[0].status, "DUE")
            self.assertEqual(history[1].end_date, TODAY + timedelta(days=60))
            self.assertEqual(history[1].status, "UPCOMING")

    def test_repeated_run_does_not_duplicate_alert_cycle(self) -> None:
        license_record = self._add_license("duplicate-cycle", TODAY + timedelta(days=30))

        self._run()
        self._run()

        with self.session_factory() as session:
            records = session.scalars(
                select(AlertHistory).where(
                    AlertHistory.license_id == license_record.id
                )
            ).all()
            self.assertEqual(len(records), 1)

    def test_existing_unsent_history_is_updated_to_current_status(self) -> None:
        license_record = self._add_license("status-update", TODAY + timedelta(days=30))

        with self.session_factory() as session:
            run_license_agent(session, today_provider=lambda: TODAY)
            session.commit()
        with self.session_factory() as session:
            run_license_agent(
                session,
                today_provider=lambda: TODAY + timedelta(days=1),
            )
            session.commit()

        with self.session_factory() as session:
            history = session.scalar(
                select(AlertHistory).where(
                    AlertHistory.license_id == license_record.id
                )
            )
            self.assertEqual(history.status, "MISSED")

    def test_orchestrator_commits_when_it_owns_the_session(self) -> None:
        license_record = self._add_license("owned-session", TODAY + timedelta(days=30))

        with patch("app.agent.license_agent.SessionLocal", self.session_factory):
            results = run_license_agent(today_provider=lambda: TODAY)

        self.assertEqual(results[0]["license_id"], license_record.id)
        with self.session_factory() as session:
            self.assertEqual(
                session.scalar(
                    select(AlertHistory).where(
                        AlertHistory.license_id == license_record.id
                    )
                ).status,
                "DUE",
            )

    def test_sent_history_is_not_overwritten(self) -> None:
        license_record = self._add_license("sent-cycle", TODAY + timedelta(days=30))
        sent_at = datetime(2026, 10, 1, tzinfo=timezone.utc)
        original_alert_date = TODAY - timedelta(days=2)
        with self.session_factory() as session:
            session.add(
                AlertHistory(
                    license_id=license_record.id,
                    employee_id=license_record.employee_id,
                    license_key=license_record.license_key,
                    end_date=license_record.end_date,
                    alert_date=original_alert_date,
                    status="sent",
                    sent_at=sent_at,
                    error_message="preserve this history",
                )
            )
            session.commit()

        self._run()

        with self.session_factory() as session:
            history = session.scalar(select(AlertHistory))
            self.assertEqual(history.status, "sent")
            self.assertEqual(history.sent_at, sent_at)
            self.assertEqual(history.alert_date, original_alert_date)
            self.assertEqual(history.error_message, "preserve this history")

    def test_inactive_license_is_excluded_from_monitoring_and_history(self) -> None:
        self._add_license(
            "inactive",
            TODAY + timedelta(days=30),
            active=False,
        )

        self.assertEqual(self._run(), [])
        with self.session_factory() as session:
            self.assertEqual(session.scalar(select(AlertHistory)), None)

    def test_empty_database_returns_no_results(self) -> None:
        with self.session_factory() as session:
            self.assertEqual(get_license_records(session), [])
            self.assertEqual(
                run_license_agent(session, today_provider=lambda: TODAY),
                [],
            )

    def test_monitor_database_errors_are_reported(self) -> None:
        with self.session_factory() as session:
            session.execute(text("DROP TABLE licenses"))
            with self.assertLogs("app.agent.monitor_agent", level="ERROR"):
                with self.assertRaises(MonitoringError):
                    get_license_records(session)

    def test_alert_date_requires_a_calendar_date(self) -> None:
        self.assertEqual(
            calculate_alert_date(date(2026, 12, 27)),
            date(2026, 11, 27),
        )
        with self.assertRaises(TypeError):
            calculate_alert_date(datetime(2026, 12, 27))

    def test_today_uses_asia_kolkata_calendar_date(self) -> None:
        with patch.object(settings, "APP_TIMEZONE", "Asia/Kolkata"), patch(
            "app.agent.date_agent.datetime"
        ) as clock:
            clock.now.side_effect = lambda zone: datetime(
                2026, 11, 27, 20, 0, tzinfo=timezone.utc
            ).astimezone(zone)
            self.assertEqual(get_today(), date(2026, 11, 28))
            self.assertEqual(clock.now.call_args.args[0].key, "Asia/Kolkata")

    def test_results_include_the_required_structured_fields(self) -> None:
        self._add_license("structured", TODAY + timedelta(days=30))

        result = self._run()[0]

        self.assertEqual(
            set(result),
            {
                "license_id",
                "employee_id",
                "license_name",
                "end_date",
                "alert_date",
                "status",
                "explanation",
            },
        )
        self.assertTrue(result["explanation"])


if __name__ == "__main__":
    unittest.main()
