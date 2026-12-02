"""Database-derived Master Excel export with safe file replacement."""

import json
import os
from pathlib import Path
import shutil
import uuid
from datetime import datetime

from openpyxl import Workbook, load_workbook
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.database.db import DATA_DIR
from app.database.models import Employee, License, RenewalHistory


MASTER_WORKBOOK_PATH = DATA_DIR / "employee_licenses.xlsx"
MASTER_COLUMNS = (
    "Employee ID",
    "Employee Name",
    "Department",
    "License Name",
    "License Key",
    "Start Date",
    "End Date",
    "Active",
    "Updated At",
)
RENEWAL_COLUMNS = (
    "Employee ID",
    "License",
    "Old Expiry Date",
    "New Expiry Date",
    "Renewal Date",
    "Updated At",
    "Source",
)


def export_master_workbook(
    session: Session,
    output_path: str | Path | None = None,
) -> dict[str, int | str]:
    """Regenerate the Master workbook from committed database records."""
    configured_path = output_path or session.info.get(
        "master_workbook_path", MASTER_WORKBOOK_PATH
    )
    path = Path(configured_path).expanduser().resolve()
    path.parent.mkdir(parents=True, exist_ok=True)
    employee_rows = session.scalars(
        select(Employee).order_by(Employee.employee_id)
    ).all()
    employees = {employee.employee_id: employee for employee in employee_rows}
    licenses = session.scalars(
        select(License).order_by(License.employee_id, License.license_name, License.id)
    ).all()
    extra_data_by_license: dict[int, dict[str, object]] = {}
    dynamic_columns: list[str] = []
    standard_column_names = {column.casefold() for column in MASTER_COLUMNS}
    for license_record in licenses:
        try:
            extra_data = json.loads(license_record.extra_data_json)
        except json.JSONDecodeError as exc:
            raise RuntimeError(
                f"Stored Excel fields for license {license_record.id} are invalid."
            ) from exc
        if not isinstance(extra_data, dict):
            raise RuntimeError(
                f"Stored Excel fields for license {license_record.id} are invalid."
            )
        extra_data_by_license[license_record.id] = extra_data
        for column in extra_data:
            if (
                isinstance(column, str)
                and column.casefold() not in standard_column_names
                and column not in dynamic_columns
            ):
                dynamic_columns.append(column)
    renewal_rows = session.scalars(
        select(RenewalHistory).order_by(
            RenewalHistory.renewal_date, RenewalHistory.id
        )
    ).all()

    workbook = Workbook()
    master_sheet = workbook.active
    master_sheet.title = "Master"
    master_sheet.append((*MASTER_COLUMNS, *dynamic_columns))
    for license_record in licenses:
        employee = employees.get(license_record.employee_id)
        dynamic_values = extra_data_by_license[license_record.id]
        master_sheet.append(
            (
                license_record.employee_id,
                employee.employee_name if employee else license_record.employee_name,
                employee.department if employee else None,
                license_record.license_name,
                license_record.license_key,
                license_record.start_date,
                license_record.end_date,
                license_record.active,
                license_record.updated_at.replace(tzinfo=None)
                if license_record.updated_at.tzinfo
                else license_record.updated_at,
                *(
                    dynamic_values.get(column)
                    for column in dynamic_columns
                ),
            )
        )

    history_sheet = workbook.create_sheet("Renewal History")
    history_sheet.append(RENEWAL_COLUMNS)
    for history in renewal_rows:
        history_sheet.append(
            (
                history.employee_id,
                history.license_name,
                history.old_end_date,
                history.new_end_date,
                history.renewal_date,
                history.updated_at.replace(tzinfo=None)
                if history.updated_at.tzinfo
                else history.updated_at,
                history.source,
            )
        )

    temporary_path = path.with_name(f".{path.stem}.{uuid.uuid4().hex}.tmp.xlsx")
    backup_path = path.with_suffix(path.suffix + ".bak")
    try:
        workbook.save(temporary_path)
        workbook.close()
        if path.exists():
            shutil.copy2(path, backup_path)
        os.replace(temporary_path, path)
    except Exception:
        workbook.close()
        if temporary_path.exists():
            temporary_path.unlink()
        raise

    verification_workbook = load_workbook(path, read_only=True, data_only=True)
    try:
        verified_master = verification_workbook["Master"]
        verified_rows = verified_master.iter_rows(values_only=True)
        verified_headers = next(verified_rows, ())
        column_indexes = {
            str(header): index
            for index, header in enumerate(verified_headers)
            if header is not None
        }
        required_headers = set(MASTER_COLUMNS).union(dynamic_columns)
        if not required_headers.issubset(column_indexes):
            raise RuntimeError("The generated Master workbook headers did not verify.")

        def date_value(value: object) -> object:
            return value.date() if isinstance(value, datetime) else value

        expected_records: dict[tuple[str, str], dict[str, object]] = {}
        for license_record in licenses:
            employee = employees.get(license_record.employee_id)
            extra_data = extra_data_by_license[license_record.id]
            expected_records[
                (license_record.employee_id, license_record.license_key)
            ] = {
                "Employee Name": (
                    employee.employee_name if employee else license_record.employee_name
                ),
                "Department": employee.department if employee else None,
                "License Name": license_record.license_name,
                "Start Date": license_record.start_date,
                "End Date": license_record.end_date,
                "Active": license_record.active,
                **{
                    column: extra_data.get(column)
                    for column in dynamic_columns
                },
            }

        verified_keys: set[tuple[str, str]] = set()
        for row in verified_rows:
            employee_id = row[column_indexes["Employee ID"]]
            license_key = row[column_indexes["License Key"]]
            key = (str(employee_id), str(license_key))
            expected = expected_records.get(key)
            if expected is None or key in verified_keys:
                raise RuntimeError(
                    "The generated Master workbook records did not verify."
                )
            for column, expected_value in expected.items():
                actual_value = row[column_indexes[column]]
                if column in {"Start Date", "End Date"}:
                    actual_value = date_value(actual_value)
                if actual_value != expected_value:
                    raise RuntimeError(
                        "The generated Master workbook records did not verify."
                    )
            verified_keys.add(key)

        verified_records = len(verified_keys)
        verified_history = verification_workbook["Renewal History"].max_row - 1
        if (
            verified_records != len(licenses)
            or verified_keys != set(expected_records)
            or verified_history != len(renewal_rows)
        ):
            raise RuntimeError("The generated Master workbook did not verify.")
    finally:
        verification_workbook.close()

    return {
        "path": str(path),
        "records": len(licenses),
        "renewal_history_rows": len(renewal_rows),
        "verification_status": "VERIFIED",
    }
