"""Authenticated API for isolated, live-model AI agent test runs."""

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.exc import SQLAlchemyError

from app.agent.agent_test_runner import (
    get_latest_test_run,
    get_test_run,
    import_excel_test,
    preview_excel_test,
    run_test_case,
    start_test_run,
)
from app.security import require_api_token


router = APIRouter(
    prefix="/api/agent-tests",
    tags=["ai-agent-tests"],
    dependencies=[Depends(require_api_token)],
)


def _run_error(exc: Exception) -> HTTPException:
    if isinstance(exc, FileNotFoundError):
        return HTTPException(status_code=404, detail=str(exc))
    if isinstance(exc, ValueError):
        return HTTPException(status_code=409, detail=str(exc))
    if isinstance(exc, SQLAlchemyError):
        return HTTPException(
            status_code=500,
            detail="The isolated AI agent test could not access its test database.",
        )
    return HTTPException(
        status_code=500,
        detail="The isolated AI agent test could not be completed.",
    )


@router.post("/runs")
def create_test_run() -> dict[str, object]:
    try:
        return start_test_run()
    except (OSError, SQLAlchemyError, RuntimeError, ValueError) as exc:
        raise _run_error(exc)


@router.get("/runs/latest")
def get_latest_run() -> dict[str, object] | None:
    try:
        return get_latest_test_run()
    except (OSError, ValueError, SQLAlchemyError) as exc:
        raise _run_error(exc)


@router.get("/runs/{run_id}")
def get_run(run_id: str) -> dict[str, object]:
    try:
        return get_test_run(run_id)
    except (OSError, ValueError, SQLAlchemyError) as exc:
        raise _run_error(exc)


@router.post("/runs/{run_id}/tests/{test_id}/preview")
def preview_test(run_id: str, test_id: str) -> dict[str, object]:
    if test_id != "test3":
        raise HTTPException(
            status_code=404,
            detail="Only Test 3 supports an import preview.",
        )
    try:
        return preview_excel_test(run_id)
    except (OSError, ValueError, RuntimeError, SQLAlchemyError) as exc:
        raise _run_error(exc)


@router.post("/runs/{run_id}/tests/{test_id}/import")
def import_test(run_id: str, test_id: str) -> dict[str, object]:
    if test_id != "test3":
        raise HTTPException(
            status_code=404,
            detail="Only Test 3 supports a confirmed Excel import.",
        )
    try:
        return import_excel_test(run_id)
    except (OSError, ValueError, RuntimeError, SQLAlchemyError) as exc:
        raise _run_error(exc)


@router.post("/runs/{run_id}/tests/{test_id}/run")
def run_test(run_id: str, test_id: str) -> dict[str, object]:
    try:
        return run_test_case(run_id, test_id)
    except (OSError, ValueError, RuntimeError, SQLAlchemyError) as exc:
        raise _run_error(exc)
