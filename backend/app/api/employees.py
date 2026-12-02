"""Employee directory routes backed by the shared employee management service."""

from datetime import date
import json
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.database.db import get_db
from app.database.models import EmployeeChangeHistory
from app.security import require_api_token
from app.services.employee_management_service import (
    DuplicateEmployeeLicenseError,
    EmployeeManagementError,
    MasterWorkbookSyncError,
    add_employee_with_licenses,
    get_employee,
    list_employees,
    update_employee,
)


class EmployeeLicenseInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    license_name: str = Field(min_length=1, max_length=255)
    license_key: str | None = Field(default=None, max_length=255)
    start_date: date
    end_date: date

    @field_validator("license_name", mode="before")
    @classmethod
    def strip_license_name(cls, value: object) -> object:
        return value.strip() if isinstance(value, str) else value

    @field_validator("license_key", mode="before")
    @classmethod
    def strip_license_key(cls, value: object) -> object:
        return value.strip() if isinstance(value, str) else value


class EmployeeCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    employee_id: str = Field(min_length=1, max_length=128)
    employee_name: str = Field(min_length=1, max_length=255)
    department: str | None = Field(default=None, max_length=255)
    licenses: list[EmployeeLicenseInput] = Field(min_length=1, max_length=100)

    @field_validator("employee_id", "employee_name", mode="before")
    @classmethod
    def strip_required_text(cls, value: object) -> object:
        return value.strip() if isinstance(value, str) else value

    @field_validator("department", mode="before")
    @classmethod
    def strip_department(cls, value: object) -> object:
        return value.strip() if isinstance(value, str) else value


class EmployeeUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    employee_name: str | None = Field(default=None, min_length=1, max_length=255)
    department: str | None = Field(default=None, max_length=255)

    @field_validator("employee_name", mode="before")
    @classmethod
    def strip_employee_name(cls, value: object) -> object:
        return value.strip() if isinstance(value, str) else value

    @field_validator("department", mode="before")
    @classmethod
    def strip_department(cls, value: object) -> object:
        return value.strip() if isinstance(value, str) else value

    @model_validator(mode="after")
    def require_update_fields(self) -> "EmployeeUpdate":
        if self.employee_name is None and self.department is None:
            raise ValueError("At least one employee field must be provided.")
        return self


router = APIRouter(
    prefix="/api/employees",
    tags=["employees"],
    dependencies=[Depends(require_api_token)],
)


@router.get("")
def get_employees(session: Session = Depends(get_db)) -> list[dict[str, Any]]:
    try:
        return list_employees(session)
    except SQLAlchemyError:
        raise HTTPException(
            status_code=500, detail="Employees could not be loaded."
        ) from None


@router.post("", status_code=201)
def create_employee(
    payload: EmployeeCreate,
    session: Session = Depends(get_db),
) -> dict[str, Any]:
    try:
        saved = add_employee_with_licenses(
            session,
            employee_id=payload.employee_id,
            employee_name=payload.employee_name,
            department=payload.department,
            licenses=[
                license_input.model_dump()
                for license_input in payload.licenses
            ],
        )
    except DuplicateEmployeeLicenseError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except EmployeeManagementError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except MasterWorkbookSyncError as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc
    except SQLAlchemyError:
        session.rollback()
        raise HTTPException(
            status_code=500, detail="The employee could not be created."
        ) from None
    return saved


@router.get("/{employee_id}")
def get_employee_details(
    employee_id: str,
    session: Session = Depends(get_db),
) -> dict[str, Any]:
    try:
        employee = get_employee(session, employee_id)
    except SQLAlchemyError:
        raise HTTPException(
            status_code=500, detail="The employee could not be loaded."
        ) from None
    if employee is None:
        raise HTTPException(status_code=404, detail="Employee not found.")
    return employee


@router.get("/{employee_id}/change-history")
def get_employee_change_history(
    employee_id: str,
    limit: int = Query(default=100, ge=1, le=500),
    session: Session = Depends(get_db),
) -> list[dict[str, Any]]:
    try:
        records = session.scalars(
            select(EmployeeChangeHistory)
            .where(EmployeeChangeHistory.employee_id == employee_id)
            .order_by(EmployeeChangeHistory.changed_at.desc())
            .limit(limit)
        ).all()
    except SQLAlchemyError:
        raise HTTPException(
            status_code=500, detail="Employee change history could not be loaded."
        ) from None
    result = []
    for record in records:
        try:
            changes = json.loads(record.changes_json)
        except json.JSONDecodeError:
            raise HTTPException(
                status_code=500,
                detail="Employee change history contains invalid data.",
            ) from None
        result.append(
            {
                "id": record.id,
                "employee_id": record.employee_id,
                "license_id": record.license_id,
                "entity_type": record.entity_type,
                "changes": changes,
                "source": record.source,
                "changed_at": record.changed_at.isoformat(),
            }
        )
    return result


@router.put("/{employee_id}")
def update_employee_details(
    employee_id: str,
    payload: EmployeeUpdate,
    session: Session = Depends(get_db),
) -> dict[str, Any]:
    try:
        update_employee(
            session,
            employee_id=employee_id,
            employee_name=payload.employee_name,
            department=payload.department,
        )
        employee = get_employee(session, employee_id)
    except EmployeeManagementError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except MasterWorkbookSyncError as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc
    except SQLAlchemyError:
        session.rollback()
        raise HTTPException(
            status_code=500, detail="The employee could not be updated."
        ) from None
    if employee is None:
        raise HTTPException(status_code=404, detail="Employee not found.")
    return employee
