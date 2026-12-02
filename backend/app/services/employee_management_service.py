"""Validated employee and license operations shared by API and agent tools."""

from datetime import date
import json
from typing import Any

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.orm import Session

from app.agent.date_agent import get_today
from app.agent.decision_agent import evaluate_license
from app.database.models import (
    Employee,
    EmployeeChangeHistory,
    License,
    RenewalHistory,
    normalize_license_key,
    normalize_license_name,
    utc_now,
)
from app.services.history_service import record_alert_status
from app.services.master_excel_service import export_master_workbook


class EmployeeManagementError(ValueError):
    """A user-correctable employee/license validation error."""


class DuplicateEmployeeLicenseError(EmployeeManagementError):
    """The Employee ID and License Key pair already exists."""


class MasterWorkbookSyncError(RuntimeError):
    """The database commit succeeded, but Master Excel synchronization failed."""


def record_employee_change(
    session: Session,
    *,
    employee_id: str,
    entity_type: str,
    changes: dict[str, tuple[Any, Any]],
    source: str,
    license_id: int | None = None,
) -> None:
    if not changes:
        return
    employee = session.get(Employee, employee_id)
    if employee is None:
        license_record = (
            session.get(License, license_id)
            if license_id is not None
            else session.scalar(
                select(License)
                .where(License.employee_id == employee_id)
                .order_by(License.id)
                .limit(1)
            )
        )
        if license_record is None:
            raise EmployeeManagementError(
                "A change-history entry requires an existing employee record."
            )
        session.add(
            Employee(
                employee_id=employee_id,
                employee_name=license_record.employee_name,
            )
        )
        session.flush()
    session.add(
        EmployeeChangeHistory(
            employee_id=employee_id,
            license_id=license_id,
            entity_type=entity_type,
            changes_json=json.dumps(
                {
                    field_name: {"old": old_value, "new": new_value}
                    for field_name, (old_value, new_value) in changes.items()
                },
                ensure_ascii=False,
                default=str,
            ),
            source=source,
        )
    )


def _sync_master_workbook(session: Session) -> dict[str, int | str]:
    try:
        session.commit()
        export = export_master_workbook(session)
        session.commit()
        return export
    except (OSError, ValueError, RuntimeError, SQLAlchemyError) as exc:
        session.rollback()
        raise MasterWorkbookSyncError(
            "The database change was committed, but the Master Excel workbook "
            "could not be synchronized. Run the Master Excel export to repair it."
        ) from exc


def add_employee_license(
    session: Session,
    *,
    employee_id: str,
    employee_name: str,
    license_name: str,
    license_key: str,
    start_date: date,
    end_date: date,
    department: str | None = None,
    source: str = "manual_api",
) -> License:
    employee_id = employee_id.strip()
    employee_name = employee_name.strip()
    license_name = license_name.strip()
    license_key = normalize_license_key(license_key)
    department = department.strip() if department else None
    if not employee_id or not employee_name or not license_name:
        raise EmployeeManagementError(
            "Employee ID, employee name, and license name are required."
        )
    if start_date > end_date:
        raise EmployeeManagementError("Start date must be on or before end date.")

    try:
        with session.begin():
            existing_licenses = session.scalars(
                select(License).where(License.employee_id == employee_id)
            ).all()
            normalized_license_name = normalize_license_name(license_name)
            if any(
                normalize_license_name(existing.license_name)
                == normalized_license_name
                and existing.end_date == end_date
                for existing in existing_licenses
            ):
                raise DuplicateEmployeeLicenseError(
                    "A license with this Employee ID, normalized License Name, "
                    "and End Date already exists."
                )
            existing = session.scalar(
                select(License.id).where(
                    License.employee_id == employee_id,
                    License.license_key == license_key,
                )
            )
            if existing is not None:
                raise DuplicateEmployeeLicenseError(
                    "A license with this Employee ID and License Key already exists."
                )
            employee = session.get(Employee, employee_id)
            employee_changes: dict[str, tuple[Any, Any]] = {}
            if employee is not None:
                if employee.employee_name.casefold() != employee_name.casefold():
                    raise EmployeeManagementError(
                        "This Employee ID already belongs to a different employee name; "
                        "use the employee update operation."
                    )
                if (
                    department
                    and employee.department
                    and employee.department.casefold() != department.casefold()
                ):
                    raise EmployeeManagementError(
                        "This employee already has a different department; "
                        "use the employee update operation."
                    )
                if department and not employee.department:
                    employee.department = department
                    employee.updated_at = utc_now()
                    employee_changes["department"] = (None, department)
            else:
                employee = Employee(
                    employee_id=employee_id,
                    employee_name=employee_name,
                    department=department,
                )
                session.add(employee)
                employee_changes = {
                    "employee_name": (None, employee_name),
                    "department": (None, department),
                }

            license_record = License(
                employee_id=employee_id,
                employee_name=employee_name,
                license_name=license_name,
                license_key=license_key,
                start_date=start_date,
                end_date=end_date,
            )
            session.add(license_record)
            session.flush()
            record_employee_change(
                session,
                employee_id=employee_id,
                entity_type="employee",
                changes=employee_changes,
                source=source,
            )
            record_employee_change(
                session,
                employee_id=employee_id,
                license_id=license_record.id,
                entity_type="license",
                changes={
                    "license_name": (None, license_name),
                    "license_key": (None, license_key),
                    "start_date": (None, start_date),
                    "end_date": (None, end_date),
                },
                source=source,
            )
    except IntegrityError as exc:
        session.rollback()
        raise DuplicateEmployeeLicenseError(
            "A license with this Employee ID and License Key already exists."
        ) from exc

    _sync_master_workbook(session)
    return license_record


def merge_imported_license(
    session: Session,
    record: dict[str, Any],
    *,
    source: str = "excel_import",
) -> tuple[str, License]:
    employee_id = record["employee_id"]
    license_key = normalize_license_key(record["license_key"])
    license_record = session.scalar(
        select(License).where(
            License.employee_id == employee_id,
            License.license_key == license_key,
        )
    )
    employee = session.get(Employee, employee_id)

    if license_record is None:
        employee_name = record.get("employee_name")
        license_name = record.get("license_name")
        start_date = record.get("start_date")
        end_date = record.get("end_date")
        if not employee_name or not license_name or start_date is None or end_date is None:
            raise EmployeeManagementError(
                "A new license requires Employee Name, License Name, Start Date, "
                "and End Date."
            )
        if start_date > end_date:
            raise EmployeeManagementError(
                "Start Date must be on or before End Date."
            )
        department = record.get("department")
        employee_changes: dict[str, tuple[Any, Any]] = {}
        if employee is None:
            employee = Employee(
                employee_id=employee_id,
                employee_name=employee_name,
                department=department,
            )
            session.add(employee)
            employee_changes = {
                "employee_name": (None, employee_name),
                "department": (None, department),
            }
        else:
            if employee.employee_name != employee_name:
                previous_name = employee.employee_name
                employee.employee_name = employee_name
                for related_license in session.scalars(
                    select(License).where(License.employee_id == employee_id)
                ):
                    if related_license.employee_name != employee_name:
                        record_employee_change(
                            session,
                            employee_id=employee_id,
                            license_id=related_license.id,
                            entity_type="license",
                            changes={
                                "employee_name": (
                                    related_license.employee_name,
                                    employee_name,
                                )
                            },
                            source=source,
                        )
                    related_license.employee_name = employee_name
                employee_changes["employee_name"] = (
                    previous_name,
                    employee_name,
                )
            if department and employee.department != department:
                employee_changes["department"] = (employee.department, department)
                employee.department = department
            if employee_changes:
                employee.updated_at = utc_now()
        license_record = License(
            employee_id=employee_id,
            employee_name=employee_name,
            license_name=license_name,
            license_key=license_key,
            start_date=start_date,
            end_date=end_date,
            extra_data_json=json.dumps(
                record.get("extra_data", {}),
                ensure_ascii=False,
                allow_nan=False,
            ),
        )
        session.add(license_record)
        session.flush()
        record_employee_change(
            session,
            employee_id=employee_id,
            entity_type="employee",
            changes=employee_changes,
            source=source,
        )
        new_license_changes: dict[str, tuple[Any, Any]] = {
            "employee_name": (None, employee_name),
            "license_name": (None, license_name),
            "license_key": (None, license_key),
            "start_date": (None, start_date),
            "end_date": (None, end_date),
        }
        new_license_changes.update(
            {
                f"extra_data.{field_name}": (None, value)
                for field_name, value in record.get("extra_data", {}).items()
            }
        )
        record_employee_change(
            session,
            employee_id=employee_id,
            license_id=license_record.id,
            entity_type="license",
            changes=new_license_changes,
            source=source,
        )
        return "added", license_record

    changed = False
    employee_changes: dict[str, tuple[Any, Any]] = {}
    license_changes: dict[str, tuple[Any, Any]] = {}
    employee_created = employee is None
    if employee is None:
        employee = Employee(
            employee_id=employee_id,
            employee_name=license_record.employee_name,
        )
        session.add(employee)
        employee_changes["employee_name"] = (None, license_record.employee_name)
        changed = True
    old_license_name = license_record.license_name
    employee_name = record.get("employee_name")
    if employee_name:
        if employee.employee_name != employee_name:
            employee_changes["employee_name"] = (
                None if employee_created else employee.employee_name,
                employee_name,
            )
            employee.employee_name = employee_name
            employee.updated_at = utc_now()
            changed = True
        for related_license in session.scalars(
            select(License).where(License.employee_id == employee_id)
        ):
            if related_license.employee_name == employee_name:
                continue
            previous_name = related_license.employee_name
            related_license.employee_name = employee_name
            changed = True
            if related_license.id == license_record.id:
                license_changes["employee_name"] = (
                    previous_name,
                    employee_name,
                )
            else:
                record_employee_change(
                    session,
                    employee_id=employee_id,
                    license_id=related_license.id,
                    entity_type="license",
                    changes={"employee_name": (previous_name, employee_name)},
                    source=source,
                )

    department = record.get("department")
    if department:
        if employee.department != department:
            employee_changes["department"] = (employee.department, department)
            employee.department = department
            employee.updated_at = utc_now()
            changed = True

    license_name = record.get("license_name")
    if license_name and license_record.license_name != license_name:
        license_changes["license_name"] = (
            license_record.license_name,
            license_name,
        )
        license_record.license_name = license_name
        changed = True

    start_date = record.get("start_date")
    end_date = record.get("end_date")
    new_start_date = start_date or license_record.start_date
    new_end_date = end_date or license_record.end_date
    if new_start_date > new_end_date:
        raise EmployeeManagementError("Start Date must be on or before End Date.")
    if start_date is not None and license_record.start_date != start_date:
        license_changes["start_date"] = (
            license_record.start_date,
            start_date,
        )
        license_record.start_date = start_date
        changed = True
    if end_date is not None and license_record.end_date != end_date:
        old_end_date = license_record.end_date
        license_changes["end_date"] = (old_end_date, end_date)
        license_record.end_date = end_date
        session.add(
            RenewalHistory(
                license_id=license_record.id,
                employee_id=license_record.employee_id,
                license_name=old_license_name,
                old_end_date=old_end_date,
                new_end_date=end_date,
                renewal_date=get_today(),
                updated_at=utc_now(),
                source=source,
            )
        )
        if license_record.active:
            decision = evaluate_license({"end_date": end_date}, get_today())
            record_alert_status(
                session,
                {
                    "id": license_record.id,
                    "employee_id": license_record.employee_id,
                    "license_name": license_record.license_name,
                    "license_key": license_record.license_key,
                    "end_date": end_date,
                },
                decision["alert_date"],
                decision["status"],
            )
        changed = True

    incoming_extra = record.get("extra_data", {})
    if not isinstance(incoming_extra, dict):
        raise EmployeeManagementError("Additional Excel fields are invalid.")
    try:
        stored_extra = json.loads(license_record.extra_data_json)
    except json.JSONDecodeError as exc:
        raise EmployeeManagementError(
            "Stored additional Excel fields are invalid."
        ) from exc
    for key, value in incoming_extra.items():
        if value is not None and value != "":
            if stored_extra.get(key) != value:
                license_changes[f"extra_data.{key}"] = (
                    stored_extra.get(key),
                    value,
                )
                stored_extra[key] = value
                changed = True
    if changed:
        license_record.extra_data_json = json.dumps(
            stored_extra,
            ensure_ascii=False,
            allow_nan=False,
        )
        license_record.updated_at = utc_now()
        session.flush()
        record_employee_change(
            session,
            employee_id=employee_id,
            entity_type="employee",
            changes=employee_changes,
            source=source,
        )
        record_employee_change(
            session,
            employee_id=employee_id,
            license_id=license_record.id,
            entity_type="license",
            changes=license_changes,
            source=source,
        )
        return "updated", license_record
    return "unchanged", license_record


def add_employee_with_licenses(
    session: Session,
    *,
    employee_id: str,
    employee_name: str,
    department: str | None,
    licenses: list[dict[str, Any]],
    source: str = "manual_api",
) -> dict[str, Any]:
    employee_id = employee_id.strip()
    employee_name = employee_name.strip()
    department = department.strip() if department else None
    if not employee_id or not employee_name or not licenses:
        raise EmployeeManagementError(
            "Employee ID, employee name, and at least one license are required."
        )

    normalized_licenses: list[dict[str, Any]] = []
    seen_keys: set[str] = set()
    seen_identities: set[tuple[str, date]] = set()
    for item in licenses:
        license_name = item["license_name"].strip()
        license_key = normalize_license_key(item.get("license_key") or license_name)
        identity = (normalize_license_name(license_name), item["end_date"])
        if not license_name:
            raise EmployeeManagementError("License name cannot be blank.")
        if license_key in seen_keys or identity in seen_identities:
            raise DuplicateEmployeeLicenseError(
                "The request contains a duplicate employee, normalized license "
                "name, and end date."
            )
        if item["start_date"] > item["end_date"]:
            raise EmployeeManagementError(
                "License start date must be on or before its end date."
            )
        seen_keys.add(license_key)
        seen_identities.add(identity)
        normalized_licenses.append(
            {
                "license_name": license_name,
                "license_key": license_key,
                "start_date": item["start_date"],
                "end_date": item["end_date"],
            }
        )

    try:
        with session.begin():
            employee = session.get(Employee, employee_id)
            employee_changes: dict[str, tuple[Any, Any]] = {}
            if employee is not None:
                if employee.employee_name.casefold() != employee_name.casefold():
                    raise EmployeeManagementError(
                        "This Employee ID already belongs to a different employee name; "
                        "use the employee update operation."
                    )
                if (
                    department
                    and employee.department
                    and employee.department.casefold() != department.casefold()
                ):
                    raise EmployeeManagementError(
                        "This employee already has a different department; "
                        "use the employee update operation."
                    )
                if department and not employee.department:
                    employee.department = department
                    employee.updated_at = utc_now()
                    employee_changes["department"] = (None, department)
            else:
                employee = Employee(
                    employee_id=employee_id,
                    employee_name=employee_name,
                    department=department,
                )
                session.add(employee)
                employee_changes = {
                    "employee_name": (None, employee_name),
                    "department": (None, department),
                }

            existing_licenses = session.scalars(
                select(License).where(License.employee_id == employee_id)
            ).all()
            existing_keys = {license.license_key for license in existing_licenses}
            duplicate_keys = existing_keys.intersection(seen_keys)
            duplicate_identities = any(
                normalize_license_name(existing.license_name)
                == normalize_license_name(item["license_name"])
                and existing.end_date == item["end_date"]
                for existing in existing_licenses
                for item in normalized_licenses
            )
            if duplicate_keys or duplicate_identities:
                raise DuplicateEmployeeLicenseError(
                    "A license with this Employee ID, normalized License Name, "
                    "and End Date already exists."
                )
            new_licenses = [
                License(
                    employee_id=employee_id,
                    employee_name=employee_name,
                    license_name=item["license_name"],
                    license_key=item["license_key"],
                    start_date=item["start_date"],
                    end_date=item["end_date"],
                )
                for item in normalized_licenses
            ]
            session.add_all(new_licenses)
            session.flush()
            record_employee_change(
                session,
                employee_id=employee_id,
                entity_type="employee",
                changes=employee_changes,
                source=source,
            )
            for license_record in new_licenses:
                record_employee_change(
                    session,
                    employee_id=employee_id,
                    license_id=license_record.id,
                    entity_type="license",
                    changes={
                        "employee_name": (None, employee_name),
                        "license_name": (None, license_record.license_name),
                        "license_key": (None, license_record.license_key),
                        "start_date": (None, license_record.start_date),
                        "end_date": (None, license_record.end_date),
                    },
                    source=source,
                )
    except IntegrityError as exc:
        session.rollback()
        raise DuplicateEmployeeLicenseError(
            "This Employee ID or one of its license keys already exists."
        ) from exc

    _sync_master_workbook(session)
    employee_data = get_employee(session, employee_id)
    if employee_data is None:
        raise RuntimeError("The new employee could not be verified after saving.")
    return employee_data


def update_employee(
    session: Session,
    *,
    employee_id: str,
    employee_name: str | None = None,
    department: str | None = None,
    source: str = "manual_api",
) -> Employee:
    with session.begin():
        employee = session.get(Employee, employee_id)
        if employee is None:
            raise EmployeeManagementError("Employee not found.")
        changed = False
        employee_changes: dict[str, tuple[Any, Any]] = {}
        if employee_name is not None:
            name = employee_name.strip()
            if not name:
                raise EmployeeManagementError("Employee name cannot be blank.")
            if name != employee.employee_name:
                employee_changes["employee_name"] = (
                    employee.employee_name,
                    name,
                )
                employee.employee_name = name
                for license_record in session.scalars(
                    select(License).where(License.employee_id == employee_id)
                ):
                    if license_record.employee_name != name:
                        previous_name = license_record.employee_name
                        record_employee_change(
                            session,
                            employee_id=employee_id,
                            license_id=license_record.id,
                            entity_type="license",
                            changes={"employee_name": (previous_name, name)},
                            source=source,
                        )
                    license_record.employee_name = name
                changed = True
        if department is not None:
            normalized_department = department.strip()
            if normalized_department != (employee.department or ""):
                employee_changes["department"] = (
                    employee.department,
                    normalized_department or None,
                )
                employee.department = normalized_department or None
                changed = True
        if changed:
            employee.updated_at = utc_now()
            record_employee_change(
                session,
                employee_id=employee_id,
                entity_type="employee",
                changes=employee_changes,
                source=source,
            )
        session.flush()

    if changed:
        _sync_master_workbook(session)
    return employee


def renew_license(
    session: Session,
    *,
    employee_id: str,
    license_key: str,
    new_end_date: date,
    source: str = "manual",
) -> License:
    normalized_key = normalize_license_key(license_key)
    changed = False
    with session.begin():
        license_record = session.scalar(
            select(License).where(
                License.employee_id == employee_id,
                License.license_key == normalized_key,
            )
        )
        if license_record is None:
            raise EmployeeManagementError("The employee license was not found.")
        if new_end_date < license_record.start_date:
            raise EmployeeManagementError(
                "End date must be on or after the license start date."
            )
        if new_end_date < license_record.end_date:
            raise EmployeeManagementError(
                "A renewal end date must be on or after the current expiry date."
            )

        if new_end_date != license_record.end_date:
            changed = True
            old_end_date = license_record.end_date
            license_record.end_date = new_end_date
            record_employee_change(
                session,
                employee_id=employee_id,
                license_id=license_record.id,
                entity_type="license",
                changes={"end_date": (old_end_date, new_end_date)},
                source=source,
            )
            session.add(
                RenewalHistory(
                    license_id=license_record.id,
                    employee_id=license_record.employee_id,
                    license_name=license_record.license_name,
                    old_end_date=old_end_date,
                    new_end_date=new_end_date,
                    renewal_date=get_today(),
                    updated_at=utc_now(),
                    source=source,
                )
            )
            if license_record.active:
                decision = evaluate_license(
                    {"end_date": new_end_date},
                    get_today(),
                )
                record_alert_status(
                    session,
                    {
                        "id": license_record.id,
                        "employee_id": license_record.employee_id,
                        "license_name": license_record.license_name,
                        "license_key": license_record.license_key,
                        "end_date": new_end_date,
                    },
                    decision["alert_date"],
                    decision["status"],
                )
        session.flush()

    if changed:
        _sync_master_workbook(session)
    return license_record


def get_employee(session: Session, employee_id: str) -> dict[str, Any] | None:
    employee = session.get(Employee, employee_id)
    if employee is None:
        return None
    licenses = session.scalars(
        select(License)
        .where(License.employee_id == employee_id)
        .order_by(License.license_name, License.id)
    ).all()
    return {
        "employee_id": employee.employee_id,
        "employee_name": employee.employee_name,
        "department": employee.department,
        "licenses": [
            {
                "license_id": row.id,
                "license_name": row.license_name,
                "license_key": row.license_key,
                "start_date": row.start_date.isoformat(),
                "end_date": row.end_date.isoformat(),
                "active": row.active,
            }
            for row in licenses
        ],
    }


def list_employees(session: Session) -> list[dict[str, Any]]:
    return [
        employee_data
        for employee in session.scalars(
            select(Employee).order_by(Employee.employee_id)
        ).all()
        if (employee_data := get_employee(session, employee.employee_id)) is not None
    ]
