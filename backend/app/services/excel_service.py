"""Excel workbook validation and license import service."""

from datetime import date, datetime
from io import BytesIO
import json
import math
import re
from typing import Any
from zipfile import BadZipFile, LargeZipFile, ZipFile
from xml.etree.ElementTree import ParseError

from openpyxl import load_workbook
from openpyxl.utils.exceptions import InvalidFileException
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.orm import Session

from app.database.models import ImportHistory
from app.services.employee_management_service import (
    EmployeeManagementError,
    merge_imported_license,
)
from app.services.master_excel_service import export_master_workbook


MAX_UPLOAD_BYTES = 10 * 1024 * 1024
MAX_UNCOMPRESSED_BYTES = 50 * 1024 * 1024
MAX_DATA_ROWS = 50_000
MAX_COLUMNS = 256
REQUIRED_COLUMNS = (
    "Employee ID",
    "Employee Name",
    "License Name",
    "License Key",
    "Start Date",
    "End Date",
)
_FIELD_ALIASES = {
    "employee_id": {
        "employee id",
        "employee number",
        "employee no",
        "emp id",
        "staff id",
        "staff code",
    },
    "employee_name": {
        "employee name",
        "employee",
        "full name",
        "name",
        "staff name",
    },
    "department": {"department", "dept", "business unit", "team"},
    "license_name": {
        "license name",
        "license",
        "product",
        "product name",
        "software name",
        "license type",
        "certificate",
    },
    "license_key": {"license key", "license id", "subscription id"},
    "start_date": {"start date", "license start date", "valid from"},
    "end_date": {
        "end date",
        "expiry date",
        "expiration date",
        "license end date",
        "valid until",
    },
}
_FIELD_LABELS = {
    "employee_id": "Employee ID",
    "employee_name": "Employee Name",
    "department": "Department",
    "license_name": "License Name",
    "license_key": "License Key",
    "start_date": "Start Date",
    "end_date": "End Date",
}


class ExcelUploadError(ValueError):
    """An expected workbook validation or persistence error."""

    def __init__(self, message: str, status_code: int = 422) -> None:
        super().__init__(message)
        self.message = message
        self.status_code = status_code


def _is_empty(value: Any) -> bool:
    return value is None or (isinstance(value, str) and not value.strip())


def _parse_text(value: Any, column: str, *, allow_integer: bool = False) -> str:
    if isinstance(value, str):
        parsed = value.strip()
    elif allow_integer and isinstance(value, int) and not isinstance(value, bool):
        parsed = str(value)
    elif (
        allow_integer
        and isinstance(value, float)
        and math.isfinite(value)
        and value.is_integer()
    ):
        parsed = str(int(value))
    else:
        raise ValueError("must be stored as text" if column != "Employee ID" else "must be text or an integer")

    if not parsed:
        raise ValueError("is required")
    return parsed


def _parse_date(value: Any) -> date:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    if isinstance(value, str):
        parsed = value.strip()
        if re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", parsed) is None:
            raise ValueError("must be an Excel date or an ISO date (YYYY-MM-DD)")
        try:
            return date.fromisoformat(parsed)
        except ValueError as exc:
            raise ValueError("must be an Excel date or an ISO date (YYYY-MM-DD)") from exc
    raise ValueError("must be an Excel date or an ISO date (YYYY-MM-DD)")


def _normalize_header(value: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", value.casefold()).strip()


def _json_cell_value(value: Any) -> Any:
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, float) and not math.isfinite(value):
        return None
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    raise ValueError("contains a value that cannot be stored")


def inspect_excel_headers(filename: str, content: bytes) -> list[dict[str, Any]]:
    """Return worksheet names and headers without reading employee row values."""
    if not filename.lower().endswith(".xlsx"):
        raise ExcelUploadError("Only .xlsx files are accepted.", status_code=400)
    if not content:
        raise ExcelUploadError("The uploaded file is empty.")
    if len(content) > MAX_UPLOAD_BYTES:
        raise ExcelUploadError(
            f"The uploaded file exceeds the {MAX_UPLOAD_BYTES // (1024 * 1024)} MiB limit.",
            status_code=413,
        )
    try:
        with ZipFile(BytesIO(content)) as archive:
            if sum(item.file_size for item in archive.infolist()) > MAX_UNCOMPRESSED_BYTES:
                raise ExcelUploadError(
                    "The workbook expands beyond the 50 MiB processing limit.",
                    status_code=413,
                )
        workbook = load_workbook(BytesIO(content), read_only=True, data_only=True)
    except ExcelUploadError:
        raise
    except (
        BadZipFile,
        LargeZipFile,
        InvalidFileException,
        OSError,
        ValueError,
        KeyError,
        IndexError,
        ParseError,
    ) as exc:
        raise ExcelUploadError("The uploaded .xlsx file is malformed.") from exc

    try:
        return [
            {
                "worksheet": worksheet.title,
                "headers": [
                    str(value).strip()
                    for value in next(
                        worksheet.iter_rows(
                            min_row=1,
                            max_row=1,
                            max_col=MAX_COLUMNS,
                            values_only=True,
                        ),
                        (),
                    )
                    if not _is_empty(value)
                ],
            }
            for worksheet in workbook.worksheets
        ]
    finally:
        workbook.close()


def _read_workbook(
    filename: str,
    content: bytes,
    *,
    field_mapping: dict[str, str] | None = None,
    worksheet_name: str | None = None,
) -> tuple[list[tuple[str, int, dict[str, Any]]], int]:
    if not filename.lower().endswith(".xlsx"):
        raise ExcelUploadError("Only .xlsx files are accepted.", status_code=400)
    if not content:
        raise ExcelUploadError("The uploaded file is empty.")
    if len(content) > MAX_UPLOAD_BYTES:
        raise ExcelUploadError(
            f"The uploaded file exceeds the {MAX_UPLOAD_BYTES // (1024 * 1024)} MiB limit.",
            status_code=413,
        )

    try:
        with ZipFile(BytesIO(content)) as archive:
            if sum(item.file_size for item in archive.infolist()) > MAX_UNCOMPRESSED_BYTES:
                raise ExcelUploadError(
                    "The workbook expands beyond the 50 MiB processing limit.",
                    status_code=413,
                )
    except ExcelUploadError:
        raise
    except (BadZipFile, LargeZipFile, OSError) as exc:
        raise ExcelUploadError("The uploaded .xlsx file is malformed.") from exc

    try:
        workbook = load_workbook(BytesIO(content), read_only=True, data_only=True)
    except (
        BadZipFile,
        InvalidFileException,
        OSError,
        ValueError,
        KeyError,
        IndexError,
        ParseError,
    ) as exc:
        raise ExcelUploadError("The uploaded .xlsx file is malformed.") from exc

    try:
        if not workbook.worksheets:
            raise ExcelUploadError("The workbook has no readable worksheet.")
        parsed_rows: list[tuple[str, int, dict[str, Any]]] = []
        skipped_rows = 0
        total_rows = 0
        relevant_sheet_found = False
        nonempty_header_found = False
        for worksheet in workbook.worksheets:
            if worksheet_name is not None and worksheet.title != worksheet_name:
                continue
            rows = worksheet.iter_rows(
                values_only=True, max_row=MAX_DATA_ROWS + 2, max_col=MAX_COLUMNS
            )
            header_row = next(rows, None)
            if header_row is None or all(_is_empty(value) for value in header_row):
                continue
            nonempty_header_found = True

            field_indexes: dict[str, int] = {}
            mapped_headers: dict[str, tuple[str, int]] = {}
            dynamic_indexes: list[tuple[str, int]] = []
            duplicate_fields: set[str] = set()
            if field_mapping is None:
                for index, value in enumerate(header_row):
                    if not isinstance(value, str) or not value.strip():
                        continue
                    normalized = _normalize_header(value)
                    matched_field = next(
                        (
                            field_name
                            for field_name, aliases in _FIELD_ALIASES.items()
                            if normalized in aliases
                        ),
                        None,
                    )
                    if matched_field is None:
                        dynamic_indexes.append((value.strip(), index))
                    elif matched_field in field_indexes:
                        duplicate_fields.add(_FIELD_LABELS[matched_field])
                    else:
                        field_indexes[matched_field] = index
                        mapped_headers[matched_field] = (value.strip(), index)
            else:
                unknown_fields = set(field_mapping).difference(_FIELD_LABELS)
                if unknown_fields:
                    raise ExcelUploadError(
                        "The approved mapping contains unsupported LicenseIQ fields."
                    )
                used_indexes: set[int] = set()
                for field_name, source_header in field_mapping.items():
                    matches = [
                        index
                        for index, value in enumerate(header_row)
                        if isinstance(value, str)
                        and value.strip() == source_header
                    ]
                    if len(matches) != 1:
                        raise ExcelUploadError(
                            f"The approved column '{source_header}' is missing or ambiguous "
                            f"in worksheet '{worksheet.title}'."
                        )
                    index = matches[0]
                    if index in used_indexes:
                        raise ExcelUploadError(
                            "The approved mapping assigns one column to multiple fields."
                        )
                    used_indexes.add(index)
                    field_indexes[field_name] = index
                    mapped_headers[field_name] = (source_header, index)
                dynamic_indexes = [
                    (value.strip(), index)
                    for index, value in enumerate(header_row)
                    if isinstance(value, str)
                    and value.strip()
                    and index not in used_indexes
                ]

            if field_mapping is not None:
                relevant_sheet_found = True
            else:
                has_identity_headers = (
                    "employee_id" in field_indexes
                    and (
                        "license_key" in field_indexes
                        or "license_name" in field_indexes
                    )
                )
                if not has_identity_headers:
                    skipped_rows += sum(
                        1
                        for row in rows
                        if any(not _is_empty(value) for value in row)
                    )
                    continue
                relevant_sheet_found = True
            if duplicate_fields:
                names = ", ".join(sorted(duplicate_fields))
                raise ExcelUploadError(
                    f"Worksheet '{worksheet.title}' has ambiguous duplicate headers: {names}."
                )

            required_header_fields = {"employee_id"}
            if field_mapping is not None:
                required_header_fields.update(
                    {"employee_name", "start_date", "end_date"}
                )
                if not {"license_key", "license_name"}.intersection(field_indexes):
                    raise ExcelUploadError(
                        f"Worksheet '{worksheet.title}' is missing a license identity column."
                    )
            missing_columns = [
                _FIELD_LABELS[field_name]
                for field_name in sorted(
                    required_header_fields.difference(field_indexes)
                )
            ]
            if missing_columns:
                names = ", ".join(missing_columns)
                raise ExcelUploadError(
                    f"Missing required columns in worksheet '{worksheet.title}': {names}."
                )

            nonempty_sheet_rows = 0
            for row_number, row in enumerate(rows, start=2):
                total_rows += 1
                if total_rows > MAX_DATA_ROWS:
                    raise ExcelUploadError(
                        f"The workbook exceeds the {MAX_DATA_ROWS:,}-row processing limit.",
                        status_code=413,
                    )
                if all(_is_empty(value) for value in row):
                    skipped_rows += 1
                    continue
                nonempty_sheet_rows += 1
                values: dict[str, Any] = {
                    field_name: (
                        row[index] if index < len(row) else None
                    )
                    for field_name, index in field_indexes.items()
                }
                extra_data = {
                    header: _json_cell_value(row[index] if index < len(row) else None)
                    for header, index in dynamic_indexes
                    if index < len(row) and not _is_empty(row[index])
                }
                for field_name, (header, index) in mapped_headers.items():
                    if (
                        header.casefold() != _FIELD_LABELS[field_name].casefold()
                        and index < len(row)
                        and not _is_empty(row[index])
                    ):
                        extra_data[header] = _json_cell_value(row[index])
                values["extra_data"] = extra_data
                parsed_rows.append((worksheet.title, row_number, values))
            if nonempty_sheet_rows == 0:
                new_record_fields = {
                    "employee_id",
                    "employee_name",
                    "start_date",
                    "end_date",
                }
                if (
                    "license_name" not in field_indexes
                    and "license_key" not in field_indexes
                ):
                    new_record_fields.add("license_name")
                missing_columns = [
                    _FIELD_LABELS[field_name]
                    for field_name in sorted(
                        new_record_fields.difference(field_indexes)
                    )
                ]
                if missing_columns:
                    names = ", ".join(missing_columns)
                    raise ExcelUploadError(
                        f"Missing required columns in worksheet '{worksheet.title}': {names}."
                    )
        if worksheet_name is not None and not any(
            worksheet.title == worksheet_name for worksheet in workbook.worksheets
        ):
            raise ExcelUploadError(
                f"The approved worksheet '{worksheet_name}' does not exist in the workbook."
            )
        if not relevant_sheet_found:
            if not nonempty_header_found:
                raise ExcelUploadError("The workbook is empty or has no header row.")
            if field_mapping is not None:
                raise ExcelUploadError(
                    "The approved worksheet has no readable header row."
                )
            raise ExcelUploadError(
                "The workbook has no worksheet with Employee ID and License columns."
            )
        return parsed_rows, skipped_rows
    except ExcelUploadError:
        raise
    except (
        BadZipFile,
        InvalidFileException,
        OSError,
        ValueError,
        KeyError,
        IndexError,
        ParseError,
    ) as exc:
        raise ExcelUploadError("The uploaded .xlsx file is malformed.") from exc
    finally:
        workbook.close()


def _validate_rows(
    parsed_rows: list[tuple[str, int, dict[str, Any]]],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    candidates: list[dict[str, Any]] = []
    row_errors: list[dict[str, Any]] = []
    seen_pairs: set[tuple[str, str]] = set()

    for sheet_name, row_number, values in parsed_rows:
        errors: list[str] = []
        record: dict[str, Any] = {
            "employee_id": None,
            "employee_name": None,
            "department": None,
            "license_name": None,
            "license_key": None,
            "start_date": None,
            "end_date": None,
            "extra_data": values.get("extra_data", {}),
        }

        for field_name in ("employee_id", "employee_name", "department", "license_name", "license_key"):
            value = values.get(field_name)
            if _is_empty(value):
                continue
            column = _FIELD_LABELS[field_name]
            try:
                record[field_name] = _parse_text(
                    value, column, allow_integer=field_name == "employee_id"
                )
            except ValueError as exc:
                errors.append(f"{column}: {exc}")

        if not record["license_key"] and record["license_name"]:
            record["license_key"] = record["license_name"]
        if not record["employee_id"]:
            errors.append("Employee ID: is required")
        if not record["license_key"]:
            errors.append("License Key or License Name: is required")

        for field_name in ("start_date", "end_date"):
            value = values.get(field_name)
            if _is_empty(value):
                continue
            try:
                record[field_name] = _parse_date(value)
            except ValueError as exc:
                errors.append(f"{_FIELD_LABELS[field_name]}: {exc}")

        if (
            not errors
            and record["start_date"] is not None
            and record["end_date"] is not None
            and record["start_date"] > record["end_date"]
        ):
            errors.append("Start Date: must be on or before End Date.")

        if errors:
            row_errors.append(
                {
                    "row": row_number,
                    "sheet": sheet_name,
                    "category": "invalid",
                    "messages": errors,
                }
            )
            continue

        pair = (
            record["employee_id"],
            " ".join(record["license_key"].split()).casefold(),
        )
        if pair in seen_pairs:
            row_errors.append(
                {
                    "row": row_number,
                    "sheet": sheet_name,
                    "category": "duplicate",
                    "messages": [
                        "Duplicate Employee ID and License Key within this workbook."
                    ],
                }
            )
            continue

        seen_pairs.add(pair)
        candidates.append(
            {
                "row": row_number,
                "sheet": sheet_name,
                "record": record,
                "pair": pair,
            }
        )

    return candidates, row_errors


def preview_license_workbook_mapping(
    filename: str,
    content: bytes,
    *,
    worksheet_name: str,
    field_mapping: dict[str, str],
) -> dict[str, Any]:
    """Validate a model-proposed mapping and workbook rows without importing."""
    metadata = inspect_excel_headers(filename, content)
    sheet = next(
        (item for item in metadata if item["worksheet"] == worksheet_name),
        None,
    )
    if sheet is None:
        raise ExcelUploadError(
            "The mapped worksheet does not exist in the uploaded workbook."
        )

    headers = sheet["headers"]
    expected_mapping: dict[str, str] = {}
    duplicate_fields: set[str] = set()
    for header in headers:
        normalized = _normalize_header(header)
        matches = [
            field_name
            for field_name, aliases in _FIELD_ALIASES.items()
            if normalized in aliases
        ]
        if len(matches) > 1:
            duplicate_fields.update(matches)
        elif matches:
            field_name = matches[0]
            if field_name in expected_mapping:
                duplicate_fields.add(field_name)
            else:
                expected_mapping[field_name] = header

    required_fields = {
        "employee_id",
        "employee_name",
        "start_date",
        "end_date",
    }
    identity_fields = {"license_name", "license_key"} & field_mapping.keys()
    if len(identity_fields) == 1:
        required_fields.update(identity_fields)
    else:
        required_fields.add("license_name")
    missing_fields = required_fields.difference(expected_mapping)
    mapping_errors: list[str] = []
    if duplicate_fields:
        mapping_errors.append(
            "Ambiguous headers map to: "
            + ", ".join(sorted(duplicate_fields))
            + "."
        )
    if missing_fields:
        mapping_errors.append(
            "Missing required columns: "
            + ", ".join(sorted(missing_fields))
            + "."
        )
    mapping_fields_to_verify = required_fields | (
        {"license_name", "license_key"} & field_mapping.keys()
    )
    mapping_mismatch = any(
        field_mapping.get(field_name) != expected_mapping.get(field_name)
        for field_name in mapping_fields_to_verify
    ) or any(
        field_name not in mapping_fields_to_verify
        and expected_mapping.get(field_name) != header
        for field_name, header in field_mapping.items()
    )
    if mapping_mismatch:
        mapping_errors.append(
            "AI-proposed column mapping did not match the verified workbook headers."
        )

    parsed_rows: list[tuple[str, int, dict[str, Any]]] = []
    row_errors: list[dict[str, Any]] = []
    valid_rows = 0
    skipped_rows = 0
    if not mapping_errors:
        parsed_rows, skipped_rows = _read_workbook(filename, content)
        candidates, row_errors = _validate_rows(parsed_rows)
        invalid_row_numbers = {
            (issue["sheet"], issue["row"])
            for issue in row_errors
            if issue["category"] == "invalid"
        }
        for sheet_title, row_number, values in parsed_rows:
            missing_values = [
                _FIELD_LABELS[field_name]
                for field_name in (
                    "employee_name",
                    "start_date",
                    "end_date",
                )
                if _is_empty(values.get(field_name))
            ]
            if missing_values:
                row_errors.append(
                    {
                        "row": row_number,
                        "sheet": sheet_title,
                        "category": "invalid",
                        "messages": [
                            "Missing mandatory fields for a new employee/license: "
                            + ", ".join(missing_values)
                            + "."
                        ],
                    }
                )
                invalid_row_numbers.add((sheet_title, row_number))
        valid_rows = sum(
            (candidate["sheet"], candidate["row"]) not in invalid_row_numbers
            for candidate in candidates
        )

    row_errors.sort(key=lambda issue: (issue["sheet"], issue["row"]))
    return {
        "worksheet": worksheet_name,
        "field_mapping": expected_mapping,
        "mapping": [
            {
                "source": header,
                "target": _FIELD_LABELS[field_name],
                "reason": (
                    "AI-selected header matched the verified workbook alias."
                    if field_mapping.get(field_name) == header
                    else "Optional header matched a configured workbook alias."
                ),
            }
            for field_name, header in expected_mapping.items()
        ],
        "unmapped_columns": [
            header for header in headers if header not in expected_mapping.values()
        ],
        "required_fields_missing": [
            _FIELD_LABELS.get(field_name, field_name)
            for field_name in sorted(missing_fields)
        ],
        "mapping_errors": mapping_errors,
        "valid": not mapping_errors and not row_errors and valid_rows > 0,
        "total_rows": len(parsed_rows) + skipped_rows,
        "valid_rows": valid_rows,
        "invalid_rows": sum(
            issue["category"] == "invalid" for issue in row_errors
        ),
        "duplicate_rows": sum(
            issue["category"] == "duplicate" for issue in row_errors
        ),
        "row_errors": row_errors,
    }


def import_license_workbook(
    session: Session,
    filename: str,
    content: bytes,
    *,
    field_mapping: dict[str, str] | None = None,
    worksheet_name: str | None = None,
) -> dict[str, Any]:
    """Validate and merge workbook rows, preserving omitted values and history."""
    parsed_rows, skipped_rows = _read_workbook(
        filename,
        content,
        field_mapping=field_mapping,
        worksheet_name=worksheet_name,
    )
    candidates, row_errors = _validate_rows(parsed_rows)
    inserted_rows = updated_rows = unchanged_rows = 0
    result: dict[str, Any] = {}
    try:
        with session.begin():
            for candidate in candidates:
                try:
                    outcome, _ = merge_imported_license(
                        session,
                        candidate["record"],
                    )
                except EmployeeManagementError as exc:
                    row_errors.append(
                        {
                            "row": candidate["row"],
                            "sheet": candidate["sheet"],
                            "category": "invalid",
                            "messages": [str(exc)],
                        }
                    )
                    continue
                if outcome == "added":
                    inserted_rows += 1
                elif outcome == "updated":
                    updated_rows += 1
                else:
                    unchanged_rows += 1

            row_errors.sort(key=lambda issue: (issue["sheet"], issue["row"]))
            duplicate_rows = sum(
                issue["category"] == "duplicate" for issue in row_errors
            )
            invalid_rows = sum(
                issue["category"] == "invalid" for issue in row_errors
            )
            result = {
                "total_rows": len(parsed_rows) + skipped_rows,
                "valid_rows": (
                    inserted_rows + updated_rows + unchanged_rows + duplicate_rows
                ),
                "inserted_rows": inserted_rows,
                "updated_rows": updated_rows,
                "unchanged_rows": unchanged_rows,
                "duplicate_rows": duplicate_rows,
                "invalid_rows": invalid_rows,
                "validation_failures": invalid_rows,
                "skipped_rows": skipped_rows,
                "row_errors": row_errors,
            }
            import_record = ImportHistory(
                filename=filename.replace("\\", "/").rsplit("/", 1)[-1][:255],
                status="PARTIAL" if invalid_rows else "SUCCESS",
                summary_json=json.dumps(result, ensure_ascii=False),
            )
            session.add(import_record)
            session.flush()
            result["import_history_id"] = import_record.id
            import_record.summary_json = json.dumps(result, ensure_ascii=False)
    except IntegrityError as exc:
        raise ExcelUploadError(
            "The upload conflicted with another database write; no rows were saved. Retry the upload.",
            status_code=409,
        ) from exc
    except SQLAlchemyError as exc:
        raise ExcelUploadError(
            "The database could not save the import; no rows were saved.",
            status_code=500,
        ) from exc

    try:
        export_master_workbook(session)
        session.commit()
    except (OSError, RuntimeError, ValueError, SQLAlchemyError) as exc:
        session.rollback()
        raise ExcelUploadError(
            "The import was committed, but the Master Excel workbook could not be "
            "synchronized. Run the Master Excel export to repair it.",
            status_code=500,
        ) from exc
    return result
