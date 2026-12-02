"""HTTP entry points for the model-selected employee agent."""

import logging
import sqlite3
from typing import Literal

from fastapi import APIRouter, Depends, File, Form, HTTPException, UploadFile
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.agent.employee_agent import run_employee_agent
from app.agent.employee_tools import UploadedExcel
from app.database.db import get_db
from app.database.models import AgentExecution
from app.security import require_api_token
from app.services.excel_service import MAX_UPLOAD_BYTES


logger = logging.getLogger(__name__)


def _database_error_detail(error: SQLAlchemyError) -> str:
    original_error = getattr(error, "orig", None)
    if isinstance(original_error, sqlite3.Error):
        return f"{type(error).__name__}: {original_error}"
    return type(error).__name__


READ_ONLY_AGENT_TOOLS = {
    "employee": ("get_employee",),
    "employees": ("list_employees",),
    "licenses": ("get_license_records",),
    "forecast": ("get_monthly_expiry_forecast",),
}


class AgentRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    user_input: str = Field(min_length=1, max_length=10_000)
    confirmed: bool = False
    allow_email_send: bool = False
    mode: Literal["standard", "read_only"] = Field(
        default="standard",
        description="Read-only mode restricts the model to approved query tools.",
    )
    read_only_tool: Literal[
        "employee",
        "employees",
        "licenses",
        "forecast",
    ] = Field(
        default="licenses",
        description="Selects one server-approved read-only tool family.",
    )


router = APIRouter(
    prefix="/api/agent",
    tags=["employee-agent"],
    dependencies=[Depends(require_api_token)],
)


@router.get("/history")
def get_agent_history(
    session: Session = Depends(get_db),
) -> list[dict[str, object]]:
    try:
        executions = session.scalars(
            select(AgentExecution)
            .order_by(AgentExecution.started_at.desc())
            .limit(100)
        ).all()
    except SQLAlchemyError as exc:
        logger.error(
            "Could not load agent execution history (%s).",
            type(exc).__name__,
        )
        raise HTTPException(
            status_code=500, detail="Agent execution history could not be loaded."
        ) from None
    return [
        {
            "id": execution.id,
            "user_input": execution.user_input,
            "model_name": execution.model_name,
            "model_called": execution.model_called,
            "model_call_status": execution.model_call_status,
            "ai_response": execution.ai_response,
            "selected_tool": execution.selected_tool,
            "tool_input": execution.tool_input_json,
            "tool_execution_result": execution.tool_execution_result,
            "database_changes": execution.database_changes,
            "master_excel_changes": execution.master_excel_changes,
            "email_result": execution.email_result,
            "verification_status": execution.verification_status,
            "started_at": execution.started_at.isoformat(),
            "finished_at": (
                execution.finished_at.isoformat()
                if execution.finished_at
                else None
            ),
        }
        for execution in executions
    ]


@router.post("/execute")
def execute_agent(
    payload: AgentRequest,
    session: Session = Depends(get_db),
) -> dict[str, object]:
    try:
        return run_employee_agent(
            session,
            payload.user_input,
            confirmed=payload.confirmed if payload.mode == "standard" else False,
            allow_email_send=(
                payload.allow_email_send if payload.mode == "standard" else False
            ),
            allowed_tool_names=(
                READ_ONLY_AGENT_TOOLS[payload.read_only_tool]
                if payload.mode == "read_only"
                else None
            ),
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except SQLAlchemyError as exc:
        session.rollback()
        logger.error(
            "Could not execute AI agent request (%s).",
            _database_error_detail(exc),
        )
        raise HTTPException(
            status_code=500, detail="The agent execution could not be recorded."
        ) from None


@router.post("/execute-with-excel")
async def execute_agent_with_excel(
    user_input: str = Form(min_length=1, max_length=10_000),
    confirmed: bool = Form(default=False),
    allow_email_send: bool = Form(default=False),
    preview_only: bool = Form(default=False),
    file: UploadFile = File(...),
    session: Session = Depends(get_db),
) -> dict[str, object]:
    filename = file.filename or ""
    try:
        if not filename.lower().endswith(".xlsx"):
            raise HTTPException(status_code=400, detail="Only .xlsx files are accepted.")
        content = await file.read(MAX_UPLOAD_BYTES + 1)
        if len(content) > MAX_UPLOAD_BYTES:
            raise HTTPException(
                status_code=413,
                detail=(
                    f"The uploaded file exceeds "
                    f"{MAX_UPLOAD_BYTES // (1024 * 1024)} MiB."
                ),
            )
        return run_employee_agent(
            session,
            user_input,
            confirmed=confirmed if not preview_only else False,
            allow_email_send=allow_email_send if not preview_only else False,
            uploaded_excel=UploadedExcel(filename=filename, content=content),
            allowed_tool_names=(
                ("preview_employee_excel_mapping",) if preview_only else None
            ),
        )
    except HTTPException:
        raise
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except SQLAlchemyError as exc:
        session.rollback()
        logger.error(
            "Could not execute AI agent request with Excel (%s).",
            type(exc).__name__,
        )
        raise HTTPException(
            status_code=500, detail="The agent execution could not be recorded."
        ) from None
    finally:
        await file.close()
