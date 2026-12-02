import asyncio
from datetime import date, datetime, timezone
from io import BytesIO
import json
import secrets
import tempfile
import unittest

from fastapi import FastAPI, UploadFile
from fastapi.testclient import TestClient
from openpyxl import Workbook
from openpyxl import load_workbook
from openpyxl.utils.datetime import to_excel
from sqlalchemy import create_engine, event, select
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

from app.database.db import get_db, init_db
from app.database.models import (
    Base,
    EmployeeChangeHistory,
    License,
    RenewalHistory,
)
from app.config import settings
from app.api.upload import router as upload_router, upload_licenses
from app.services.excel_service import (
    REQUIRED_COLUMNS,
    ExcelUploadError,
    import_license_workbook,
)


def make_workbook(rows=(), headers=REQUIRED_COLUMNS, date_formats=None) -> bytes:
    workbook = Workbook()
    worksheet = workbook.active
    if headers is not None:
        worksheet.append(headers)
    for row in rows:
        worksheet.append(row)
        if date_formats and headers is not None:
            for column, number_format in date_formats.items():
                worksheet.cell(
                    row=worksheet.max_row,
                    column=headers.index(column) + 1,
                ).number_format = number_format
    output = BytesIO()
    workbook.save(output)
    workbook.close()
    return output.getvalue()


def valid_row(
    employee_id="emp-1",
    employee_name="Ada Example",
    license_name="Product",
    license_key="KEY-123",
    start_date=date(2026, 1, 1),
    end_date=date(2027, 1, 1),
):
    return [
        employee_id,
        employee_name,
        license_name,
        license_key,
        start_date,
        end_date,
    ]


class ExcelUploadTests(unittest.TestCase):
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
        def enable_foreign_keys(connection: object, record: object) -> None:
            connection.execute("PRAGMA foreign_keys=ON")
            self.master_temp_dir = tempfile.TemporaryDirectory()
        init_db(self.engine)
        self.master_workbook_path = (
            f"{self.master_temp_dir.name}\\LicenseIQ_Master.xlsx"
        )
        self.session_factory = sessionmaker(
            bind=self.engine,
            autoflush=False,
            expire_on_commit=False,
            class_=Session,
                info={"master_workbook_path": self.master_workbook_path},
        )
        self.app = FastAPI()
        self.app.include_router(upload_router)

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

    def test_valid_workbook_inserts_normalized_license(self) -> None:
        with self.session_factory() as session:
            result = import_license_workbook(
                session, "licenses.xlsx", make_workbook([valid_row(license_key=" KEY-123 ")])
            )

            saved = session.scalar(select(License))
            self.assertEqual(result["total_rows"], 1)
            self.assertEqual(result["valid_rows"], 1)
            self.assertEqual(result["inserted_rows"], 1)
            self.assertEqual(result["duplicate_rows"], 0)
            self.assertEqual(result["invalid_rows"], 0)
            self.assertEqual(saved.license_key, "key-123")
            self.assertEqual(saved.start_date, date(2026, 1, 1))

    def test_upload_endpoint_accepts_multipart_file_and_returns_summary(self) -> None:
        upload = UploadFile(
            filename="licenses.xlsx",
            file=BytesIO(make_workbook([valid_row()])),
        )
        with self.session_factory() as session:
            result = asyncio.run(upload_licenses(upload, session))

            self.assertEqual(result["total_rows"], 1)
            self.assertEqual(result["inserted_rows"], 1)
            self.assertEqual(result["row_errors"], [])

    def test_missing_required_columns_rejects_workbook(self) -> None:
        headers = ["Employee ID", "Employee Name", "License Key"]
        with self.session_factory() as session:
            with self.assertRaisesRegex(ExcelUploadError, "Missing required columns"):
                import_license_workbook(session, "licenses.xlsx", make_workbook([], headers))
            self.assertIsNone(session.scalar(select(License)))

    def test_invalid_date_value_is_reported_and_not_inserted(self) -> None:
        row = valid_row(start_date="not-a-date")
        with self.session_factory() as session:
            result = import_license_workbook(
                session, "licenses.xlsx", make_workbook([row])
            )
            self.assertEqual(result["invalid_rows"], 1)
            self.assertEqual(result["inserted_rows"], 0)
            self.assertIn("Start Date", result["row_errors"][0]["messages"][0])
            self.assertIsNone(session.scalar(select(License)))

    def test_start_date_after_end_date_is_invalid_and_not_inserted(self) -> None:
        row = valid_row(start_date=date(2027, 2, 1), end_date=date(2027, 1, 1))
        with self.session_factory() as session:
            result = import_license_workbook(
                session, "licenses.xlsx", make_workbook([row])
            )
            self.assertEqual(result["invalid_rows"], 1)
            self.assertEqual(result["inserted_rows"], 0)
            self.assertIn("on or before", result["row_errors"][0]["messages"][0])
            self.assertIsNone(session.scalar(select(License)))

    def test_duplicate_rows_in_workbook_insert_only_first(self) -> None:
        rows = [
            valid_row(license_key=" Key-123 "),
            valid_row(license_key="key-123", license_name="Different Product"),
        ]
        with self.session_factory() as session:
            result = import_license_workbook(
                session, "licenses.xlsx", make_workbook(rows)
            )
            saved = session.scalars(select(License)).all()
            self.assertEqual(result["total_rows"], 2)
            self.assertEqual(result["inserted_rows"], 1)
            self.assertEqual(result["valid_rows"], 2)
            self.assertEqual(result["duplicate_rows"], 1)
            self.assertEqual(result["invalid_rows"], 0)
            self.assertEqual(len(saved), 1)
            self.assertEqual(saved[0].license_name, "Product")

    def test_reimporting_same_workbook_is_idempotent(self) -> None:
        content = make_workbook(
            [
                valid_row(
                    employee_id="emp-repeat",
                    employee_name="Repeat Example",
                    license_name="Product",
                    license_key="PRODUCT-1",
                )
            ]
        )
        with self.session_factory() as session:
            first = import_license_workbook(session, "first.xlsx", content)
            second = import_license_workbook(session, "second.xlsx", content)
            licenses = session.scalars(select(License)).all()
            self.assertEqual(first["inserted_rows"], 1)
            self.assertEqual(second["inserted_rows"], 0)
            self.assertEqual(second["updated_rows"], 0)
            self.assertEqual(second["unchanged_rows"], 1)
            self.assertEqual(len(licenses), 1)

    def test_existing_record_is_updated_without_losing_its_expiry_history(self) -> None:
        with self.session_factory() as session:
            session.add(
                License(
                    employee_id="emp-1",
                    employee_name="Original Name",
                    license_name="Original Product",
                    license_key="KEY-123",
                    start_date=date(2026, 1, 1),
                    end_date=date(2027, 1, 1),
                )
            )
            session.commit()

            result = import_license_workbook(
                session,
                "licenses.xlsx",
                make_workbook(
                    [
                        valid_row(
                            employee_name="Changed Name",
                            license_name="Changed Product",
                            license_key=" key-123 ",
                            end_date=date(2028, 1, 1),
                        )
                    ]
                ),
            )
            saved = session.scalar(select(License))
            self.assertEqual(result["updated_rows"], 1)
            self.assertEqual(result["duplicate_rows"], 0)
            self.assertEqual(result["valid_rows"], 1)
            self.assertEqual(result["inserted_rows"], 0)
            self.assertEqual(saved.employee_name, "Changed Name")
            self.assertEqual(saved.license_name, "Changed Product")
            history = session.scalar(select(RenewalHistory))
            change = session.scalar(
                select(EmployeeChangeHistory).where(
                    EmployeeChangeHistory.entity_type == "license"
                )
            )
            self.assertEqual(history.old_end_date, date(2027, 1, 1))
            self.assertEqual(history.new_end_date, date(2028, 1, 1))
            self.assertEqual(change.source, "excel_import")
            self.assertEqual(
                json.loads(change.changes_json)["end_date"],
                {"old": "2027-01-01", "new": "2028-01-01"},
            )

    def test_blank_cells_preserve_existing_database_values(self) -> None:
        initial = valid_row()
        with self.session_factory() as session:
            import_license_workbook(
                session,
                "initial.xlsx",
                make_workbook([initial]),
            )
            blank_update = [
                "emp-1",
                None,
                None,
                "KEY-123",
                None,
                None,
            ]
            result = import_license_workbook(
                session,
                "update.xlsx",
                make_workbook([blank_update]),
            )
            header_only_update = import_license_workbook(
                session,
                "missing-columns.xlsx",
                make_workbook(
                    [["emp-1", "KEY-123"]],
                    headers=["Employee ID", "License Key"],
                ),
            )
            saved = session.scalar(select(License))
            self.assertEqual(result["unchanged_rows"], 1)
            self.assertEqual(header_only_update["unchanged_rows"], 1)
            self.assertEqual(saved.employee_name, "Ada Example")
            self.assertEqual(saved.license_name, "Product")
            self.assertEqual(saved.start_date, date(2026, 1, 1))
            self.assertEqual(saved.end_date, date(2027, 1, 1))

    def test_alias_headers_multiple_sheets_and_dynamic_columns_are_preserved(self) -> None:
        workbook = Workbook()
        first = workbook.active
        first.title = "Staff"
        first.append(
            [
                "Staff ID",
                "Name",
                "Department",
                "Product",
                "Start Date",
                "Expiry Date",
                "Cost Center",
            ]
        )
        first.append(
            [
                "staff-1",
                "Ada Example",
                "Engineering",
                "Platform",
                date(2026, 1, 1),
                date(2027, 1, 1),
                "CC-10",
            ]
        )
        second = workbook.create_sheet("Other Licenses")
        second.append(REQUIRED_COLUMNS)
        second.append(valid_row(employee_id="staff-2", license_key="key-2"))
        output = BytesIO()
        workbook.save(output)
        workbook.close()

        with self.session_factory() as session:
            result = import_license_workbook(
                session,
                "multiple.xlsx",
                output.getvalue(),
            )
            saved = session.scalars(
                select(License).order_by(License.employee_id)
            ).all()
            master = load_workbook(
                self.master_workbook_path,
                read_only=True,
                data_only=True,
            )
            try:
                sheet = master["Master"]
                headers = next(sheet.iter_rows(min_row=1, max_row=1, values_only=True))
                row = next(sheet.iter_rows(min_row=2, max_row=2, values_only=True))
                self.assertIn("Cost Center", headers)
                self.assertIn("Staff ID", headers)
                self.assertEqual(row[headers.index("Cost Center")], "CC-10")
                self.assertEqual(row[headers.index("Staff ID")], "staff-1")
                self.assertIn("Renewal History", master.sheetnames)
            finally:
                master.close()

            self.assertEqual(result["inserted_rows"], 2)
            self.assertEqual(result["import_history_id"], 1)
            self.assertEqual(len(saved), 2)
            self.assertEqual(saved[0].employee_id, "staff-1")
            self.assertTrue(saved[0].extra_data_json != "{}")

    def test_empty_workbook_is_rejected(self) -> None:
        with self.session_factory() as session:
            with self.assertRaisesRegex(ExcelUploadError, "empty"):
                import_license_workbook(
                    session, "licenses.xlsx", make_workbook(headers=None)
                )
            self.assertIsNone(session.scalar(select(License)))

    def test_malformed_workbook_is_rejected(self) -> None:
        with self.session_factory() as session:
            with self.assertRaisesRegex(ExcelUploadError, "malformed"):
                import_license_workbook(session, "licenses.xlsx", b"not an xlsx archive")
            self.assertIsNone(session.scalar(select(License)))

    def test_non_xlsx_extension_is_rejected(self) -> None:
        with self.session_factory() as session:
            with self.assertRaisesRegex(ExcelUploadError, "Only .xlsx"):
                import_license_workbook(session, "licenses.csv", b"ignored")
            self.assertIsNone(session.scalar(select(License)))

    def test_valid_rows_insert_while_invalid_rows_remain_uninserted(self) -> None:
        rows = [
            valid_row(employee_id="valid-employee"),
            valid_row(employee_id="invalid-employee", end_date="bad-date"),
        ]
        with self.session_factory() as session:
            result = import_license_workbook(
                session, "licenses.xlsx", make_workbook(rows)
            )
            saved = session.scalars(select(License)).all()
            self.assertEqual(result["total_rows"], 2)
            self.assertEqual(result["inserted_rows"], 1)
            self.assertEqual(result["invalid_rows"], 1)
            self.assertEqual([license.employee_id for license in saved], ["valid-employee"])

    def test_http_upload_accepts_multipart_and_persists_valid_record(self) -> None:
        response = self.client.post(
            "/api/licenses/upload",
            files={
                "file": (
                    "licenses.xlsx",
                    make_workbook([valid_row()]),
                    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                )
            },
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.json(),
            {
                "total_rows": 1,
                "valid_rows": 1,
                "inserted_rows": 1,
                "updated_rows": 0,
                "unchanged_rows": 0,
                "duplicate_rows": 0,
                "invalid_rows": 0,
                "validation_failures": 0,
                "skipped_rows": 0,
                "import_history_id": 1,
                "row_errors": [],
            },
        )
        with self.session_factory() as session:
            saved = session.scalar(select(License))
            self.assertEqual(saved.employee_id, "emp-1")
            self.assertEqual(saved.license_key, "key-123")

    def test_http_upload_requires_a_file(self) -> None:
        response = self.client.post("/api/licenses/upload", data={})

        self.assertEqual(response.status_code, 422)

    def test_http_upload_rejects_non_xlsx_file_type(self) -> None:
        response = self.client.post(
            "/api/licenses/upload",
            files={"file": ("licenses.csv", b"not an Excel file", "text/csv")},
        )

        self.assertEqual(response.status_code, 400)
        self.assertIn(".xlsx", response.json()["detail"])

    def test_http_upload_rejects_missing_required_headers(self) -> None:
        response = self.client.post(
            "/api/licenses/upload",
            files={
                "file": (
                    "licenses.xlsx",
                    make_workbook([], ["Employee ID", "License Key"]),
                    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                )
            },
        )

        self.assertEqual(response.status_code, 422)
        self.assertIn("Missing required columns", response.json()["detail"])

    def test_http_upload_reports_invalid_date_without_inserting_row(self) -> None:
        response = self.client.post(
            "/api/licenses/upload",
            files={
                "file": (
                    "licenses.xlsx",
                    make_workbook([valid_row(start_date="not-a-date")]),
                    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                )
            },
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["invalid_rows"], 1)
        self.assertEqual(response.json()["inserted_rows"], 0)
        self.assertEqual(response.json()["row_errors"][0]["category"], "invalid")
        with self.session_factory() as session:
            self.assertIsNone(session.scalar(select(License)))

    def test_http_upload_deduplicates_internal_whitespace_and_case(self) -> None:
        response = self.client.post(
            "/api/licenses/upload",
            files={
                "file": (
                    "licenses.xlsx",
                    make_workbook(
                        [
                            valid_row(license_key=" KEY   Alpha "),
                            valid_row(
                                license_key="key alpha",
                                license_name="Different Product",
                            ),
                        ]
                    ),
                    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                )
            },
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["total_rows"], 2)
        self.assertEqual(response.json()["inserted_rows"], 1)
        self.assertEqual(response.json()["duplicate_rows"], 1)
        self.assertEqual(response.json()["row_errors"][0]["category"], "duplicate")
        with self.session_factory() as session:
            saved = session.scalars(select(License)).all()
            self.assertEqual(len(saved), 1)
            self.assertEqual(saved[0].license_key, "key alpha")

    def test_http_upload_counts_blank_invalid_and_inserted_rows_separately(self) -> None:
        response = self.client.post(
            "/api/licenses/upload",
            files={
                "file": (
                    "licenses.xlsx",
                    make_workbook(
                        [
                            valid_row(employee_id="valid-employee"),
                            [None] * len(REQUIRED_COLUMNS),
                            valid_row(employee_id="invalid-employee", end_date="bad-date"),
                        ]
                    ),
                    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                )
            },
        )

        self.assertEqual(response.status_code, 200)
        summary = response.json()
        self.assertEqual(summary["total_rows"], 3)
        self.assertEqual(summary["valid_rows"], 1)
        self.assertEqual(summary["inserted_rows"], 1)
        self.assertEqual(summary["duplicate_rows"], 0)
        self.assertEqual(summary["invalid_rows"], 1)
        self.assertEqual(summary["skipped_rows"], 1)
        self.assertEqual(
            summary["inserted_rows"]
            + summary["duplicate_rows"]
            + summary["invalid_rows"]
            + summary["skipped_rows"],
            summary["total_rows"],
        )

    def test_http_upload_accepts_date_datetime_and_formatted_serial_cells(self) -> None:
        rows = [
            valid_row(employee_id="date", start_date=date(2026, 1, 1)),
            valid_row(
                employee_id="datetime",
                start_date=datetime(2026, 1, 1, 15, 30),
            ),
            valid_row(
                employee_id="formatted-serial",
                start_date=to_excel(date(2026, 1, 1)),
                end_date=to_excel(date(2027, 1, 1)),
            ),
        ]
        response = self.client.post(
            "/api/licenses/upload",
            files={
                "file": (
                    "licenses.xlsx",
                    make_workbook(
                        rows,
                        date_formats={
                            "Start Date": "yyyy-mm-dd",
                            "End Date": "yyyy-mm-dd",
                        },
                    ),
                    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                )
            },
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["inserted_rows"], 3)
        with self.session_factory() as session:
            saved = session.scalars(select(License)).all()
            self.assertEqual(len(saved), 3)
            self.assertTrue(all(record.start_date == date(2026, 1, 1) for record in saved))

    def test_http_upload_rejects_unformatted_serial_and_timezone_bearing_text(self) -> None:
        raw_serial = to_excel(date(2026, 1, 1))
        rows = [
            valid_row(
                employee_id="serial",
                start_date=raw_serial,
            ),
            valid_row(
                employee_id="timezone",
                start_date="2026-01-01T00:00:00+05:30",
            ),
            valid_row(
                employee_id="compact-date",
                start_date="20260101",
            ),
            valid_row(
                employee_id="week-date",
                start_date="2026-W01-1",
            ),
        ]
        response = self.client.post(
            "/api/licenses/upload",
            files={
                "file": (
                    "licenses.xlsx",
                    make_workbook(rows),
                    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                )
            },
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["invalid_rows"], 4)
        self.assertEqual(response.json()["inserted_rows"], 0)

    def test_timezone_aware_python_datetime_cannot_be_saved_as_an_excel_cell(self) -> None:
        workbook = Workbook()
        worksheet = workbook.active
        worksheet.append(REQUIRED_COLUMNS)
        worksheet.append(
            valid_row(start_date=datetime(2026, 1, 1, tzinfo=timezone.utc))
        )

        with self.assertRaisesRegex(TypeError, "timezones"):
            workbook.save(BytesIO())
        workbook.close()

    def test_http_upload_rolls_back_all_batch_inserts_on_database_failure(self) -> None:
        with self.session_factory() as session:
            session.add(
                License(
                    employee_id="existing",
                    employee_name="Existing Employee",
                    license_name="Existing Product",
                    license_key="existing-key",
                    start_date=date(2026, 1, 1),
                    end_date=date(2027, 1, 1),
                )
            )
            session.commit()

        with self.engine.begin() as connection:
            connection.exec_driver_sql(
                """
                CREATE TRIGGER fail_license_insert
                BEFORE INSERT ON licenses
                WHEN NEW.employee_id = 'force-failure'
                BEGIN
                    SELECT RAISE(ABORT, 'forced test failure');
                END
                """
            )

        response = self.client.post(
            "/api/licenses/upload",
            files={
                "file": (
                    "licenses.xlsx",
                    make_workbook(
                        [
                            valid_row(employee_id="new-before-failure"),
                            valid_row(employee_id="force-failure"),
                            valid_row(employee_id="new-after-failure"),
                        ]
                    ),
                    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                )
            },
        )

        self.assertEqual(response.status_code, 409)
        self.assertIn("no rows were saved", response.json()["detail"])
        with self.session_factory() as session:
            records = session.scalars(select(License)).all()
            self.assertEqual([record.employee_id for record in records], ["existing"])


if __name__ == "__main__":
    unittest.main()
