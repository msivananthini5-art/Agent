from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta
import json
import os
from pathlib import Path
import tempfile
import smtplib
from threading import Barrier
import unittest
from unittest.mock import MagicMock, patch
from zoneinfo import ZoneInfo

from apscheduler.schedulers.background import BackgroundScheduler
from sqlalchemy import create_engine, event, select
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

from app.agent.date_agent import calculate_alert_date
from app.agent.email_agent import run_email_agent
from app.agent.license_agent import run_license_agent
from app.agent.monitor_agent import get_license_records
from app.agent.scheduler import (
    DAILY_JOB_ID,
    _record_scheduler_event,
    _run_scheduled_job,
    build_scheduler,
    is_scheduler_running,
    start_scheduler,
    stop_scheduler,
)
from app.config import Settings, settings
from app.database.db import init_db
from app.database.models import AgentEvent, AlertHistory, Base, EmailAudit, License
from app.services.ai_content_service import ManagerEmailCopy
from app.services.notification_service import send_due_license_notifications
import app.services.notification_service as notifications


TODAY = date(2026, 11, 27)
EMAIL_SETTINGS = {
    "EMAIL_ENABLED": "true",
    "SMTP_HOST": "smtp.gmail.com",
    "SMTP_PORT": "587",
    "SMTP_USERNAME": "licenseiq@example.com",
    "SMTP_PASSWORD": "test-password-never-send",
    "EMAIL_FROM": "licenseiq@example.com",
    "PROJECT_MANAGER_EMAIL": "manager@example.com",
    "APP_TIMEZONE": "Asia/Kolkata",
}


class EmailNotificationTests(unittest.TestCase):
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
        self.ai_copy_patcher = patch(
            "app.services.notification_service.generate_manager_email_copy",
            return_value=ManagerEmailCopy(
                subject="License expiry review",
                introduction="Please review the verified license records below.",
            ),
        )
        self.ai_copy_patcher.start()

    def tearDown(self) -> None:
        self.ai_copy_patcher.stop()
        stop_scheduler()
        Base.metadata.drop_all(self.engine)
        self.engine.dispose()

    def _add_license(
        self,
        employee_id: str,
        end_date: date,
        *,
        license_name: str | None = None,
        license_key: str | None = None,
    ) -> License:
        license_record = License(
            employee_id=employee_id,
            employee_name=f"Employee {employee_id}",
            license_name=license_name or f"License {employee_id}",
            license_key=license_key or f"private-key-{employee_id}",
            start_date=date(2026, 1, 1),
            end_date=end_date,
        )
        with self.session_factory() as session:
            session.add(license_record)
            session.commit()
            session.refresh(license_record)
        return license_record

    def _mock_smtp(self) -> MagicMock:
        smtp = MagicMock()
        smtp.__enter__.return_value = smtp
        smtp.send_message.return_value = {}
        return smtp

    def _run(self):
        return send_due_license_notifications(
            today_provider=lambda: TODAY,
            session_factory=self.session_factory,
        )

    def test_email_disabled_prevents_sending_and_records_event(self) -> None:
        self._add_license("disabled", TODAY + timedelta(days=30))

        with patch.object(settings, "EMAIL_ENABLED", "false"), patch(
            "app.services.notification_service.get_license_records",
            wraps=get_license_records,
        ) as monitor, patch(
            "app.services.notification_service.smtplib.SMTP"
        ) as smtp:
            summary = self._run()

        smtp.assert_not_called()
        monitor.assert_called_once()
        self.assertTrue(summary.disabled)
        with self.session_factory() as session:
            self.assertEqual(len(session.scalars(select(AlertHistory)).all()), 0)
            event_record = session.scalar(select(AgentEvent))
            self.assertEqual(event_record.status, "email_disabled")
            self.assertEqual(event_record.event_type, "delivery_disabled")
        self.assertEqual(summary.checked, 1)
        self.assertEqual(summary.due, 1)
        self.assertEqual(
            summary.skipped_reason,
            "Automated email is disabled by EMAIL_ENABLED.",
        )

    def test_scheduled_email_agent_uses_monitor_and_counts_when_email_disabled(self) -> None:
        self._add_license("scheduled-monitor", TODAY + timedelta(days=30))

        with patch.object(settings, "EMAIL_ENABLED", "false"), patch(
            "app.services.notification_service.get_license_records",
            wraps=get_license_records,
        ) as monitor, patch(
            "app.services.notification_service.smtplib.SMTP"
        ) as smtp:
            summary = run_email_agent(
                today_provider=lambda: TODAY,
                session_factory=self.session_factory,
            )

        self.assertEqual(summary.checked, 1)
        self.assertEqual(summary.due, 1)
        self.assertEqual(summary.sent, 0)
        self.assertTrue(summary.disabled)
        monitor.assert_called_once()
        smtp.assert_not_called()

    def test_smtp_environment_aliases_are_supported(self) -> None:
        with patch.dict(
            os.environ,
            {
                "SMTP_USERNAME": "",
                "SMTP_USER": "smtp-alias@example.com",
                "PROJECT_MANAGER_EMAIL": "",
                "PM_EMAIL": "manager-alias@example.com",
            },
        ):
            alias_settings = Settings()

        self.assertEqual(alias_settings.SMTP_USERNAME, "smtp-alias@example.com")
        self.assertEqual(
            alias_settings.PROJECT_MANAGER_EMAIL,
            "manager-alias@example.com",
        )

    def test_operational_configuration_is_read_from_environment(self) -> None:
        with patch.dict(
            os.environ,
            {
                "TIMEZONE": "Asia/Kolkata",
                "ALERT_DAYS": "30",
                "SCHEDULE_HOUR": "9",
                "SCHEDULE_MINUTE": "0",
                "EMAIL_ENABLED": "true",
            },
        ):
            loaded = Settings()

        self.assertEqual(loaded.APP_TIMEZONE, "Asia/Kolkata")
        self.assertEqual(loaded.ALERT_DAYS, 30)
        self.assertEqual(loaded.SCHEDULE_HOUR, 9)
        self.assertEqual(loaded.SCHEDULE_MINUTE, 0)
        self.assertEqual(loaded.EMAIL_ENABLED, "true")

    def test_only_project_manager_is_an_smtp_recipient(self) -> None:
        self._add_license("recipient", TODAY + timedelta(days=30))
        smtp = self._mock_smtp()

        with patch.multiple(settings, **EMAIL_SETTINGS), patch(
            "app.services.notification_service.smtplib.SMTP",
            return_value=smtp,
        ):
            summary = self._run()

        self.assertEqual(summary.sent, 1)
        send_call = smtp.send_message.call_args
        message = send_call.args[0]
        self.assertEqual(
            send_call.kwargs["to_addrs"],
            ["manager@example.com"],
        )
        smtp.starttls.assert_called_once()
        smtp.login.assert_called_once_with(
            "licenseiq@example.com",
            "test-password-never-send",
        )
        self.assertEqual(message["To"], "manager@example.com")
        plain_body = message.get_body(preferencelist=("plain",)).get_content()
        html_body = message.get_body(preferencelist=("html",)).get_content()
        self.assertIn("Employee recipient |  | License recipient", plain_body)
        self.assertIn("2026-12-27", plain_body)
        self.assertIn("Employee ID", html_body)
        self.assertIn("Employee Name", html_body)
        self.assertIn("Department", html_body)
        self.assertIn("License Name", html_body)
        self.assertIn("License Start Date", html_body)
        self.assertIn("License End Date", html_body)
        self.assertIn("Alert Date", html_body)
        self.assertIn("Days Remaining", html_body)
        self.assertIn("Total licenses requiring renewal: 1", html_body)
        self.assertNotIn("test-password-never-send", str(message))
        with self.session_factory() as session:
            audit = session.scalar(select(EmailAudit))
            self.assertEqual(audit.status, "SENT")
            self.assertEqual(audit.recipient, "manager@example.com")
            self.assertTrue(audit.model_generated)
            self.assertIn("2026-12-27", audit.body)

    def test_message_has_no_employee_recipient_cc_or_bcc(self) -> None:
        self._add_license("no-copy", TODAY + timedelta(days=30))
        smtp = self._mock_smtp()

        with patch.multiple(settings, **EMAIL_SETTINGS), patch(
            "app.services.notification_service.smtplib.SMTP",
            return_value=smtp,
        ):
            self._run()

        message = smtp.send_message.call_args.args[0]
        recipients = smtp.send_message.call_args.kwargs["to_addrs"]
        self.assertEqual(recipients, ["manager@example.com"])
        self.assertIsNone(message["Cc"])
        self.assertIsNone(message["Bcc"])
        self.assertIn("Employee no-copy", message.get_body(preferencelist=("plain",)).get_content())
        self.assertNotIn("employee@example.com", recipients)

    def test_alert_date_is_thirty_calendar_days_before_expiry(self) -> None:
        end_date = TODAY + timedelta(days=30)

        self.assertEqual(calculate_alert_date(end_date), TODAY)

        self._add_license("due-date", end_date)
        smtp = self._mock_smtp()
        with patch.multiple(settings, **EMAIL_SETTINGS), patch(
            "app.services.notification_service.smtplib.SMTP",
            return_value=smtp,
        ):
            summary = self._run()

        self.assertEqual(summary.sent, 1)

    def test_multiple_due_licenses_send_one_digest_after_pending_claims(self) -> None:
        self._add_license("digest-1", TODAY + timedelta(days=30))
        self._add_license("digest-2", TODAY + timedelta(days=30))
        self._add_license("not-due", TODAY + timedelta(days=31))
        smtp = self._mock_smtp()

        def verify_pending_before_submission(*args, **kwargs):
            with self.session_factory() as session:
                histories = session.scalars(select(AlertHistory)).all()
                self.assertEqual(len(histories), 2)
                self.assertTrue(all(item.status == "PENDING" for item in histories))
            return {}

        smtp.send_message.side_effect = verify_pending_before_submission
        with patch.multiple(settings, **EMAIL_SETTINGS), patch(
            "app.services.notification_service.smtplib.SMTP",
            return_value=smtp,
        ):
            summary = self._run()

        self.assertEqual(summary.checked, 3)
        self.assertEqual(summary.due, 2)
        self.assertEqual(summary.upcoming, 1)
        self.assertEqual(summary.sent, 1)
        self.assertEqual(smtp.send_message.call_count, 1)
        message = smtp.send_message.call_args.args[0]
        self.assertEqual(
            message["Subject"],
            "License expiry review",
        )
        body = message.get_body(preferencelist=("html",)).get_content()
        self.assertIn("Employee digest-1", body)
        self.assertIn("Employee digest-2", body)
        self.assertIn("Total licenses requiring renewal: 2", body)
        self.assertEqual(
            smtp.send_message.call_args.kwargs["to_addrs"],
            ["manager@example.com"],
        )
        with self.session_factory() as session:
            histories = session.scalars(select(AlertHistory)).all()
            self.assertEqual([item.status for item in histories], ["SENT", "SENT"])

    def test_cycle_identity_uses_normalized_license_name(self) -> None:
        expiry = TODAY + timedelta(days=30)
        self._add_license(
            "same-employee",
            expiry,
            license_name="  Shared   License ",
            license_key="key-one",
        )
        self._add_license(
            "same-employee",
            expiry,
            license_name="shared license",
            license_key="key-two",
        )
        smtp = self._mock_smtp()

        with patch.multiple(settings, **EMAIL_SETTINGS), patch(
            "app.services.notification_service.smtplib.SMTP",
            return_value=smtp,
        ):
            summary = self._run()

        self.assertEqual(summary.due, 2)
        self.assertEqual(summary.sent, 1)
        self.assertEqual(smtp.send_message.call_count, 1)
        body = smtp.send_message.call_args.args[0].get_body(
            preferencelist=("plain",)
        ).get_content()
        self.assertIn("Total licenses requiring renewal: 1", body)
        with self.session_factory() as session:
            self.assertEqual(len(session.scalars(select(AlertHistory)).all()), 1)

    def test_duplicate_run_does_not_send_the_same_alert_cycle_twice(self) -> None:
        license_record = self._add_license("duplicate", TODAY + timedelta(days=30))
        smtp = self._mock_smtp()

        with patch.multiple(settings, **EMAIL_SETTINGS), patch(
            "app.services.notification_service.smtplib.SMTP",
            return_value=smtp,
        ):
            first = self._run()
            with self.session_factory() as session:
                run_license_agent(session, today_provider=lambda: TODAY)
                session.commit()
            second = self._run()

        self.assertEqual(first.sent, 1)
        self.assertEqual(second.skipped, 1)
        self.assertEqual(smtp.send_message.call_count, 1)
        with self.session_factory() as session:
            history = session.scalar(
                select(AlertHistory).where(
                    AlertHistory.license_id == license_record.id
                )
            )
            self.assertEqual(history.status, "SENT")
            self.assertIsNotNone(history.sent_at)

    def test_concurrent_runs_send_one_copy_of_an_alert_cycle(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            database_path = Path(temporary_directory) / "concurrent-alerts.db"
            engine = create_engine(
                f"sqlite:///{database_path}",
                connect_args={"check_same_thread": False, "timeout": 10},
                pool_pre_ping=True,
            )

            @event.listens_for(engine, "connect")
            def enable_foreign_keys(connection: object, _: object) -> None:
                connection.execute("PRAGMA foreign_keys=ON")
                connection.execute("PRAGMA busy_timeout=10000")

            init_db(engine)
            concurrent_factory = sessionmaker(
                bind=engine,
                autoflush=False,
                expire_on_commit=False,
                class_=Session,
            )
            with concurrent_factory() as session:
                session.add(
                    License(
                        employee_id="concurrent",
                        employee_name="Concurrent Employee",
                        license_name="Concurrent License",
                        license_key="concurrent-key",
                        start_date=date(2026, 1, 1),
                        end_date=TODAY + timedelta(days=30),
                    )
                )
                session.commit()

            smtp = self._mock_smtp()
            barrier = Barrier(2)
            original_claim = notifications._claim_due_cycles

            def synchronized_claim(candidates, today, factory):
                barrier.wait(timeout=5)
                return original_claim(candidates, today, factory)

            def send_once():
                return send_due_license_notifications(
                    today_provider=lambda: TODAY,
                    session_factory=concurrent_factory,
                )

            try:
                with patch.multiple(settings, **EMAIL_SETTINGS), patch(
                    "app.services.notification_service._claim_due_cycles",
                    side_effect=synchronized_claim,
                ), patch(
                    "app.services.notification_service.smtplib.SMTP",
                    return_value=smtp,
                ):
                    with ThreadPoolExecutor(max_workers=2) as executor:
                        summaries = list(
                            executor.map(lambda _: send_once(), range(2))
                        )

                self.assertEqual(sum(summary.sent for summary in summaries), 1)
                self.assertEqual(smtp.send_message.call_count, 1)
                with concurrent_factory() as session:
                    history = session.scalar(select(AlertHistory))
                    self.assertEqual(history.status, "SENT")
            finally:
                engine.dispose()

    def test_successful_send_records_sent_status_and_timestamp(self) -> None:
        license_record = self._add_license("sent", TODAY + timedelta(days=30))
        smtp = self._mock_smtp()

        with patch.multiple(settings, **EMAIL_SETTINGS), patch(
            "app.services.notification_service.smtplib.SMTP",
            return_value=smtp,
        ):
            self._run()

        with self.session_factory() as session:
            history = session.scalar(
                select(AlertHistory).where(
                    AlertHistory.license_id == license_record.id
                )
            )
            self.assertEqual(history.status, "SENT")
            self.assertIsNotNone(history.sent_at)
            self.assertIsNone(history.error_message)

    def test_smtp_failure_records_failed_and_is_not_retried(self) -> None:
        license_record = self._add_license("failed", TODAY + timedelta(days=30))
        smtp = self._mock_smtp()
        smtp.send_message.side_effect = smtplib.SMTPAuthenticationError(
            535,
            b"must not persist this diagnostic or credentials",
        )

        with patch.multiple(settings, **EMAIL_SETTINGS), patch(
            "app.services.notification_service.smtplib.SMTP",
            return_value=smtp,
        ):
            first = self._run()
            second = self._run()

        self.assertEqual(first.failed, 1)
        self.assertEqual(second.skipped, 1)
        self.assertEqual(smtp.send_message.call_count, 1)
        with self.session_factory() as session:
            history = session.scalar(
                select(AlertHistory).where(
                    AlertHistory.license_id == license_record.id
                )
            )
            self.assertEqual(history.status, "FAILED")
            self.assertIsNone(history.sent_at)
            self.assertIn("SMTPAuthenticationError", history.error_message)
            self.assertNotIn("test-password-never-send", history.error_message)
            self.assertNotIn("licenseiq@example.com", history.error_message)

    def test_ssl_port_uses_smtp_ssl(self) -> None:
        self._add_license("ssl", TODAY + timedelta(days=30))
        smtp = self._mock_smtp()

        with patch.multiple(settings, **{**EMAIL_SETTINGS, "SMTP_PORT": "465"}), patch(
            "app.services.notification_service.smtplib.SMTP_SSL",
            return_value=smtp,
        ) as smtp_ssl, patch(
            "app.services.notification_service.smtplib.SMTP"
        ) as smtp_starttls:
            summary = self._run()

        self.assertEqual(summary.sent, 1)
        smtp_ssl.assert_called_once()
        smtp_starttls.assert_not_called()

    def test_past_alert_date_does_not_send_or_create_history(self) -> None:
        self._add_license("late", TODAY + timedelta(days=29))
        smtp = self._mock_smtp()

        with patch.multiple(settings, **EMAIL_SETTINGS), patch(
            "app.services.notification_service.smtplib.SMTP",
            return_value=smtp,
        ):
            summary = self._run()

        smtp.assert_not_called()
        self.assertEqual(summary.sent, 0)
        self.assertEqual(summary.failed, 0)
        with self.session_factory() as session:
            self.assertEqual(len(session.scalars(select(AlertHistory)).all()), 0)

    def test_renewal_with_new_expiry_creates_a_new_sendable_cycle(self) -> None:
        license_record = self._add_license("renewal", TODAY + timedelta(days=30))
        smtp = self._mock_smtp()

        with patch.multiple(settings, **EMAIL_SETTINGS), patch(
            "app.services.notification_service.smtplib.SMTP",
            return_value=smtp,
        ):
            self.assertEqual(self._run().sent, 1)
            with self.session_factory() as session:
                renewed = session.get(License, license_record.id)
                renewed.end_date = TODAY + timedelta(days=60)
                session.commit()
            second = send_due_license_notifications(
                today_provider=lambda: TODAY + timedelta(days=30),
                session_factory=self.session_factory,
            )

        self.assertEqual(second.sent, 1)
        self.assertEqual(smtp.send_message.call_count, 2)
        with self.session_factory() as session:
            histories = session.scalars(
                select(AlertHistory)
                .where(AlertHistory.license_id == license_record.id)
                .order_by(AlertHistory.end_date)
            ).all()
            self.assertEqual(len(histories), 2)
            self.assertEqual([item.status for item in histories], ["SENT", "SENT"])

    def test_scheduled_job_runs_monitor_workflow_when_email_is_disabled(self) -> None:
        self._add_license("scheduled-job", TODAY + timedelta(days=30))

        def run_with_test_database():
            return run_email_agent(
                today_provider=lambda: TODAY,
                session_factory=self.session_factory,
            )

        with patch.object(settings, "EMAIL_ENABLED", "false"), patch(
            "app.agent.scheduler._has_execution_today",
            return_value=False,
        ), patch("app.agent.scheduler._record_scheduler_event") as record_event, patch(
            "app.agent.scheduler.run_email_agent",
            side_effect=run_with_test_database,
        ) as email_agent, patch(
            "app.services.notification_service.get_license_records",
            wraps=get_license_records,
        ) as monitor, patch(
            "app.services.notification_service.smtplib.SMTP"
        ) as smtp:
            _run_scheduled_job()

        email_agent.assert_called_once_with()
        monitor.assert_called_once()
        smtp.assert_not_called()
        completed_event = record_event.call_args_list[-1].args
        self.assertEqual(completed_event[0], "daily_job_completed")
        payload = json.loads(completed_event[1])
        self.assertEqual(payload["status"], "email_disabled")
        self.assertEqual(payload["checked"], 1)
        self.assertEqual(payload["due"], 1)


class SchedulerTests(unittest.TestCase):
    def test_daily_job_uses_nine_am_asia_kolkata(self) -> None:
        with patch.multiple(
            settings,
            APP_TIMEZONE="Asia/Kolkata",
            SCHEDULE_HOUR=9,
            SCHEDULE_MINUTE=0,
        ):
            scheduler = build_scheduler()
        job = scheduler.get_job(DAILY_JOB_ID)
        self.assertIsNotNone(job)
        self.assertEqual(job.trigger.timezone.key, "Asia/Kolkata")
        self.assertEqual(str(job.trigger.fields[5]), "9")
        self.assertEqual(str(job.trigger.fields[6]), "0")

    def test_scheduler_lifecycle_events_use_existing_agent_event_writer(self) -> None:
        with patch("app.agent.scheduler.record_agent_event") as record_event:
            _record_scheduler_event("scheduler_started", "Started.", "success")

        record_event.assert_called_once_with(
            "scheduler_started",
            "Started.",
            "success",
            agent_name="scheduler",
        )

    def test_scheduler_start_is_idempotent_with_one_daily_job(self) -> None:
        with patch("app.agent.scheduler._record_scheduler_event"), patch(
            "app.agent.scheduler.run_email_agent"
        ) as email_agent:
            first = start_scheduler(catch_up=False)
            second = start_scheduler(catch_up=True)
            try:
                self.assertIs(first, second)
                self.assertTrue(is_scheduler_running())
                self.assertEqual(
                    [job.id for job in first.get_jobs()],
                    [DAILY_JOB_ID],
                )
                email_agent.assert_not_called()
            finally:
                stop_scheduler()
            self.assertFalse(is_scheduler_running())

    def test_scheduler_restart_runs_at_most_one_same_day_catch_up(self) -> None:
        from app.services.notification_service import NotificationSummary

        with patch("app.agent.scheduler._record_scheduler_event"), patch(
            "app.agent.scheduler._has_execution_today",
            side_effect=[False, True],
        ), patch(
            "app.agent.scheduler.datetime"
        ) as clock, patch(
            "app.agent.scheduler.run_email_agent"
        ) as email_agent:
            clock.now.return_value = datetime(
                2026,
                11,
                27,
                10,
                0,
                tzinfo=ZoneInfo("Asia/Kolkata"),
            )
            email_agent.return_value = NotificationSummary()
            first = start_scheduler(catch_up=True)
            self.assertTrue(is_scheduler_running())
            stop_scheduler()
            self.assertFalse(is_scheduler_running())
            second = start_scheduler(catch_up=True)
            try:
                self.assertIsNot(first, second)
                self.assertEqual(email_agent.call_count, 1)
            finally:
                stop_scheduler()
            self.assertFalse(is_scheduler_running())

    def test_scheduler_does_not_run_startup_catch_up_before_nine(self) -> None:
        from app.services.notification_service import NotificationSummary

        with patch("app.agent.scheduler._record_scheduler_event"), patch(
            "app.agent.scheduler._has_execution_today"
        ) as execution_check, patch(
            "app.agent.scheduler.datetime"
        ) as clock, patch(
            "app.agent.scheduler.run_email_agent"
        ) as email_agent:
            clock.now.return_value = datetime(
                2026,
                11,
                27,
                8,
                59,
                tzinfo=ZoneInfo("Asia/Kolkata"),
            )
            email_agent.return_value = NotificationSummary()
            scheduler = start_scheduler(catch_up=True)
            try:
                execution_check.assert_not_called()
                email_agent.assert_not_called()
            finally:
                stop_scheduler()

if __name__ == "__main__":
    unittest.main()
