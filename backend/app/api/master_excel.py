"""Download the latest database-backed Master Excel workbook."""

import json

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import FileResponse
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.database.db import get_db
from app.database.models import EmployeeChangeHistory, ImportHistory
from app.security import require_api_token
from app.services.master_excel_service import export_master_workbook


router = APIRouter(
    prefix="/api/master-excel",
    tags=["master-excel"],
    dependencies=[Depends(require_api_token)],
)


@router.get("/change-history")
def get_change_history(
    employee_id: str | None = None,
    limit: int = Query(default=100, ge=1, le=500),
    session: Session = Depends(get_db),
) -> list[dict[str, object]]:
    statement = select(EmployeeChangeHistory).order_by(
        EmployeeChangeHistory.changed_at.desc()
    )
    if employee_id:
        statement = statement.where(
            EmployeeChangeHistory.employee_id == employee_id
        )
    try:
        records = session.scalars(statement.limit(limit)).all()
    except SQLAlchemyError:
        raise HTTPException(
            status_code=500, detail="Change history could not be loaded."
        ) from None
    result: list[dict[str, object]] = []
    for record in records:
        try:
            changes = json.loads(record.changes_json)
        except json.JSONDecodeError:
            raise HTTPException(
                status_code=500,
                detail="Change history contains invalid data.",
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


@router.get("")
def download_master_excel(session: Session = Depends(get_db)) -> FileResponse:
    try:
        export = export_master_workbook(session)
    except (OSError, RuntimeError, ValueError, SQLAlchemyError) as exc:
        raise HTTPException(
            status_code=500,
            detail="The Master Excel workbook could not be generated.",
        ) from exc
    return FileResponse(
        path=str(export["path"]),
        filename="LicenseIQ_Master.xlsx",
        media_type=(
            "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
        ),
    )


@router.get("/import-history")
def get_import_history(
    limit: int = Query(default=50, ge=1, le=200),
    session: Session = Depends(get_db),
) -> list[dict[str, object]]:
    try:
        records = session.scalars(
            select(ImportHistory)
            .order_by(ImportHistory.created_at.desc())
            .limit(limit)
        ).all()
    except SQLAlchemyError:
        raise HTTPException(
            status_code=500, detail="Excel import history could not be loaded."
        ) from None
    return [
        {
            "id": record.id,
            "filename": record.filename,
            "status": record.status,
            "summary": record.summary_json,
            "created_at": record.created_at.isoformat(),
        }
        for record in records
    ]
