"""Deterministic license dashboard summary route."""

from typing import Literal

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy import func, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.agent.date_agent import get_today
from app.agent.decision_agent import evaluate_license
from app.database.db import get_db
from app.database.models import License
from app.security import require_api_token


LicenseStatus = Literal["UPCOMING", "DUE", "MISSED", "EXPIRED"]
_STATUSES: tuple[LicenseStatus, ...] = ("UPCOMING", "DUE", "MISSED", "EXPIRED")


class DashboardSummary(BaseModel):
    total_licenses: int
    active_licenses: int
    upcoming: int
    due: int
    missed: int
    expired: int


router = APIRouter(
    prefix="/api",
    tags=["dashboard"],
    dependencies=[Depends(require_api_token)],
)


@router.get("/dashboard", response_model=DashboardSummary, include_in_schema=False)
@router.get("/dashboard/summary", response_model=DashboardSummary)
def get_dashboard(session: Session = Depends(get_db)) -> DashboardSummary:
    try:
        total_licenses = session.scalar(select(func.count()).select_from(License)) or 0
        active_licenses = session.scalars(
            select(License).where(License.active.is_(True))
        ).all()
    except SQLAlchemyError:
        raise HTTPException(
            status_code=500,
            detail="Dashboard data could not be loaded.",
        ) from None

    today = get_today()
    counts = {status: 0 for status in _STATUSES}
    for license_record in active_licenses:
        decision = evaluate_license({"end_date": license_record.end_date}, today)
        counts[decision["status"]] += 1

    return DashboardSummary(
        total_licenses=total_licenses,
        active_licenses=len(active_licenses),
        upcoming=counts["UPCOMING"],
        due=counts["DUE"],
        missed=counts["MISSED"],
        expired=counts["EXPIRED"],
    )
