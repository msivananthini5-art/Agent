"""Paginated alert-history API route."""

from datetime import date, datetime
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel
from sqlalchemy import func, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.database.db import get_db
from app.database.models import AlertHistory, License
from app.security import require_api_token


AlertStatus = Literal[
    "UPCOMING",
    "DUE",
    "MISSED",
    "EXPIRED",
    "PENDING",
    "SENDING",
    "SENT",
    "FAILED",
]


class AlertHistoryItem(BaseModel):
    id: int
    license_id: int
    employee_id: str
    license_name: str
    end_date: date
    alert_date: date
    status: AlertStatus
    sent_at: datetime | None
    created_at: datetime


class AlertHistoryPage(BaseModel):
    page: int
    page_size: int
    total: int
    items: list[AlertHistoryItem]


router = APIRouter(
    prefix="/api",
    tags=["history"],
    dependencies=[Depends(require_api_token)],
)


@router.get("/history", response_model=AlertHistoryPage, include_in_schema=False)
@router.get("/alerts/history", response_model=AlertHistoryPage)
def list_history(
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=100),
    session: Session = Depends(get_db),
) -> AlertHistoryPage:
    try:
        total = session.scalar(
            select(func.count()).select_from(AlertHistory)
        ) or 0
        rows = session.execute(
            select(AlertHistory, License.license_name)
            .join(License, License.id == AlertHistory.license_id)
            .order_by(AlertHistory.created_at.desc(), AlertHistory.id.desc())
            .offset((page - 1) * page_size)
            .limit(page_size)
        ).all()
    except SQLAlchemyError:
        raise HTTPException(
            status_code=500,
            detail="Alert history could not be loaded.",
        ) from None

    items = [
        AlertHistoryItem(
            id=history.id,
            license_id=history.license_id,
            employee_id=history.employee_id,
            license_name=license_name,
            end_date=history.end_date,
            alert_date=history.alert_date,
            status=history.status,
            sent_at=history.sent_at,
            created_at=history.created_at,
        )
        for history, license_name in rows
    ]
    return AlertHistoryPage(
        page=page,
        page_size=page_size,
        total=total,
        items=items,
    )
