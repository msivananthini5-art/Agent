"""License workbook upload endpoint."""

from typing import Literal

from fastapi import APIRouter, Depends, File, HTTPException, UploadFile
from pydantic import BaseModel
from sqlalchemy.orm import Session

from app.database.db import get_db
from app.services.excel_service import (
    MAX_UPLOAD_BYTES,
    ExcelUploadError,
    import_license_workbook,
)
from app.security import require_api_token


class UploadRowError(BaseModel):
    row: int
    sheet: str | None = None
    category: Literal["invalid", "duplicate"]
    messages: list[str]


class UploadSummary(BaseModel):
    total_rows: int
    valid_rows: int
    inserted_rows: int
    updated_rows: int
    unchanged_rows: int
    duplicate_rows: int
    invalid_rows: int
    validation_failures: int
    skipped_rows: int
    import_history_id: int
    row_errors: list[UploadRowError]


router = APIRouter(
    prefix="/api/licenses",
    tags=["licenses"],
    dependencies=[Depends(require_api_token)],
)


@router.post("/upload", response_model=UploadSummary)
async def upload_licenses(
    file: UploadFile = File(...),
    session: Session = Depends(get_db),
) -> UploadSummary:
    filename = file.filename or ""
    try:
        if not filename.lower().endswith(".xlsx"):
            raise HTTPException(status_code=400, detail="Only .xlsx files are accepted.")

        content = await file.read(MAX_UPLOAD_BYTES + 1)
        if len(content) > MAX_UPLOAD_BYTES:
            raise HTTPException(
                status_code=413,
                detail=f"The uploaded file exceeds the {MAX_UPLOAD_BYTES // (1024 * 1024)} MiB limit.",
            )

        return import_license_workbook(session, filename, content)
    except ExcelUploadError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message) from exc
    finally:
        await file.close()
