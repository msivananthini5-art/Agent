"""License listing, creation, and detail routes."""

from datetime import date, datetime, timedelta
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator
from sqlalchemy import func, or_, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.agent.date_agent import get_today
from app.agent.decision_agent import evaluate_license
from app.database.db import get_db
from app.database.models import License, RenewalHistory, normalize_license_key, utc_now
from app.security import require_api_token
from app.services.history_service import record_alert_status
from app.services.employee_management_service import (
    DuplicateEmployeeLicenseError,
    EmployeeManagementError,
    MasterWorkbookSyncError,
    add_employee_license,
    record_employee_change,
)
from app.services.master_excel_service import export_master_workbook


LicenseStatus = Literal["UPCOMING", "DUE", "MISSED", "EXPIRED"]


class LicenseListItem(BaseModel):
    id: int
    employee_id: str
    employee_name: str
    license_name: str
    start_date: date
    end_date: date
    active: bool
    alert_date: date | None
    status: LicenseStatus | None


class LicenseDetail(LicenseListItem):
    created_at: datetime
    updated_at: datetime


class RenewalHistoryItem(BaseModel):
    id: int
    employee_id: str
    license_name: str
    old_end_date: date
    new_end_date: date
    renewal_date: date
    updated_at: datetime
    source: str


class LicenseUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    end_date: date


class LicenseCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    employee_id: str = Field(min_length=1, max_length=128)
    employee_name: str = Field(min_length=1, max_length=255)
    license_name: str = Field(min_length=1, max_length=255)
    license_key: str = Field(min_length=1, max_length=255)
    start_date: date
    end_date: date
    department: str | None = Field(default=None, max_length=255)

    @field_validator("employee_id", "employee_name", "license_name", mode="before")
    @classmethod
    def strip_required_text(cls, value: object) -> object:
        if isinstance(value, str):
            value = value.strip()
            if not value:
                raise ValueError("This field is required.")
        return value

    @field_validator("license_key", mode="before")
    @classmethod
    def normalize_required_license_key(cls, value: object) -> object:
        if not isinstance(value, str):
            return value
        try:
            return normalize_license_key(value)
        except ValueError as exc:
            raise ValueError("License key is required.") from exc

    @model_validator(mode="after")
    def validate_date_range(self) -> "LicenseCreate":
        if self.start_date > self.end_date:
            raise ValueError("Start date must be on or before end date.")
        return self


class LicensePage(BaseModel):
    page: int
    page_size: int
    total: int
    items: list[LicenseListItem]


router = APIRouter(
    prefix="/api/licenses",
    tags=["licenses"],
    dependencies=[Depends(require_api_token)],
)


def _license_item(license_record: License, today: date) -> LicenseListItem:
    alert_date = None
    status = None
    if license_record.active:
        decision = evaluate_license({"end_date": license_record.end_date}, today)
        alert_date = decision["alert_date"]
        status = decision["status"]

    return LicenseListItem(
        id=license_record.id,
        employee_id=license_record.employee_id,
        employee_name=license_record.employee_name,
        license_name=license_record.license_name,
        start_date=license_record.start_date,
        end_date=license_record.end_date,
        active=license_record.active,
        alert_date=alert_date,
        status=status,
    )


@router.post("", response_model=LicenseDetail, status_code=201)
def create_license(
    payload: LicenseCreate,
    session: Session = Depends(get_db),
) -> LicenseDetail:
    try:
        license_record = add_employee_license(
            session,
            employee_id=payload.employee_id,
            employee_name=payload.employee_name,
            license_name=payload.license_name,
            license_key=payload.license_key,
            start_date=payload.start_date,
            end_date=payload.end_date,
            department=payload.department,
        )
    except DuplicateEmployeeLicenseError as exc:
        raise HTTPException(
            status_code=409,
            detail=str(exc),
        ) from exc
    except EmployeeManagementError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except MasterWorkbookSyncError as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc
    except SQLAlchemyError:
        session.rollback()
        raise HTTPException(
            status_code=500,
            detail="The license could not be created.",
        ) from None

    return LicenseDetail(
        **_license_item(license_record, get_today()).model_dump(),
        created_at=license_record.created_at,
        updated_at=license_record.updated_at,
    )


@router.get("", response_model=LicensePage)
def list_licenses(
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=100),
    search: str | None = Query(default=None, max_length=255),
    status: LicenseStatus | None = None,
    active: bool | None = None,
    session: Session = Depends(get_db),
) -> LicensePage:
    today = get_today()
    filters = [] if active is None else [License.active.is_(active)]
    if search and search.strip():
        term = f"%{search.strip()}%"
        filters.append(
            or_(
                License.employee_id.ilike(term),
                License.employee_name.ilike(term),
                License.license_name.ilike(term),
            )
        )
    if status is not None:
        filters.append(License.active.is_(True))
        if status == "EXPIRED":
            filters.append(License.end_date < today)
        elif status == "UPCOMING":
            filters.append(License.end_date > today + timedelta(days=30))
        elif status == "DUE":
            filters.append(License.end_date == today + timedelta(days=30))
        else:
            filters.extend(
                [
                    License.end_date >= today,
                    License.end_date < today + timedelta(days=30),
                ]
            )

    try:
        total = session.scalar(
            select(func.count()).select_from(License).where(*filters)
        )
        records = session.scalars(
            select(License)
            .where(*filters)
            .order_by(License.id)
            .offset((page - 1) * page_size)
            .limit(page_size)
        ).all()
    except SQLAlchemyError:
        raise HTTPException(
            status_code=500,
            detail="Licenses could not be loaded.",
        ) from None

    return LicensePage(
        page=page,
        page_size=page_size,
        total=total or 0,
        items=[_license_item(record, today) for record in records],
    )


@router.get("/{license_id}", response_model=LicenseDetail)
def get_license(
    license_id: int,
    session: Session = Depends(get_db),
) -> LicenseDetail:
    try:
        license_record = session.get(License, license_id)
    except SQLAlchemyError:
        raise HTTPException(
            status_code=500,
            detail="The license could not be loaded.",
        ) from None

    if license_record is None:
        raise HTTPException(status_code=404, detail="License not found.")

    return LicenseDetail(
        **_license_item(license_record, get_today()).model_dump(),
        created_at=license_record.created_at,
        updated_at=license_record.updated_at,
    )


@router.get("/{license_id}/renewal-history", response_model=list[RenewalHistoryItem])
def get_license_renewal_history(
    license_id: int,
    session: Session = Depends(get_db),
) -> list[RenewalHistoryItem]:
    if session.get(License, license_id) is None:
        raise HTTPException(status_code=404, detail="License not found.")
    records = session.scalars(
        select(RenewalHistory)
        .where(RenewalHistory.license_id == license_id)
        .order_by(RenewalHistory.renewal_date.desc(), RenewalHistory.id.desc())
    ).all()
    return [
        RenewalHistoryItem(
            id=record.id,
            employee_id=record.employee_id,
            license_name=record.license_name,
            old_end_date=record.old_end_date,
            new_end_date=record.new_end_date,
            renewal_date=record.renewal_date,
            updated_at=record.updated_at,
            source=record.source,
        )
        for record in records
    ]


@router.put("/{license_id}", response_model=LicenseDetail)
def update_license(
    license_id: int,
    update: LicenseUpdate,
    session: Session = Depends(get_db),
) -> LicenseDetail:
    expiry_changed = False
    try:
        with session.begin():
            license_record = session.get(License, license_id)
            if license_record is None:
                raise HTTPException(status_code=404, detail="License not found.")
            if update.end_date < license_record.start_date:
                raise HTTPException(
                    status_code=422,
                    detail="End date must be on or after the start date.",
                )

            if update.end_date != license_record.end_date:
                expiry_changed = True
                old_end_date = license_record.end_date
                license_record.end_date = update.end_date
                record_employee_change(
                    session,
                    employee_id=license_record.employee_id,
                    license_id=license_record.id,
                    entity_type="license",
                    changes={"end_date": (old_end_date, update.end_date)},
                    source="manual_api",
                )
                session.add(
                    RenewalHistory(
                        license_id=license_record.id,
                        employee_id=license_record.employee_id,
                        license_name=license_record.license_name,
                        old_end_date=old_end_date,
                        new_end_date=update.end_date,
                        renewal_date=get_today(),
                        updated_at=utc_now(),
                        source="manual",
                    )
                )
                if license_record.active:
                    today = get_today()
                    decision = evaluate_license(
                        {"end_date": license_record.end_date},
                        today,
                    )
                    record_alert_status(
                        session,
                        {
                            "id": license_record.id,
                            "employee_id": license_record.employee_id,
                            "license_name": license_record.license_name,
                            "license_key": license_record.license_key,
                            "end_date": license_record.end_date,
                        },
                        decision["alert_date"],
                        decision["status"],
                    )
    except HTTPException:
        raise
    except SQLAlchemyError:
        session.rollback()
        raise HTTPException(
            status_code=500,
            detail="The license could not be updated.",
        ) from None

    if expiry_changed:
        try:
            export_master_workbook(session)
            session.commit()
        except (OSError, ValueError, RuntimeError) as exc:
            session.rollback()
            raise HTTPException(
                status_code=500,
                detail=(
                    "The expiry date was saved, but Master Excel could not be "
                    "synchronized. Run the Master Excel export to repair it."
                ),
            ) from exc

    return LicenseDetail(
        **_license_item(license_record, get_today()).model_dump(),
        created_at=license_record.created_at,
        updated_at=license_record.updated_at,
    )
