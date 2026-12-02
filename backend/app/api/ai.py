"""Advisory AI analysis API routes."""

import json
import logging
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.agent.date_agent import get_today
from app.agent.decision_agent import evaluate_license
from app.agent.reasoning_agent import analyse_license
from app.ai.ollama_client import (
    AIConfigurationError,
    AIInvalidResponseError,
    AIServiceUnavailableError,
    AITimeoutError,
)
from app.ai.prompts import PROMPT_VERSION
from app.config import settings
from app.database.db import get_db
from app.database.models import AIAnalysis, License
from app.security import require_api_token


logger = logging.getLogger(__name__)


class AnalysisPayload(BaseModel):
    summary: str
    risk_level: Literal["LOW", "MEDIUM", "HIGH", "UNKNOWN"]
    risk_reasons: list[str]
    recommendations: list[str]
    missing_information: list[str]
    confidence: float
    disclaimer: str


class AnalysisResponse(BaseModel):
    success: bool
    license_id: int
    model: str
    analysis: AnalysisPayload


router = APIRouter(
    prefix="/api/ai",
    tags=["ai"],
    dependencies=[Depends(require_api_token)],
)


@router.post("/analyze/{license_id}", response_model=AnalysisResponse)
def analyze_license(
    license_id: int,
    session: Session = Depends(get_db),
) -> AnalysisResponse:
    try:
        license_record = session.get(License, license_id)
    except SQLAlchemyError:
        logger.error("Could not load a license for AI analysis.")
        raise HTTPException(
            status_code=500,
            detail="The license could not be loaded for analysis.",
        ) from None

    if license_record is None:
        raise HTTPException(status_code=404, detail="License not found.")

    try:
        decision = evaluate_license(
            {"end_date": license_record.end_date},
            today=get_today(),
        )
        license_facts = {
            "license_name": license_record.license_name,
            "end_date": license_record.end_date.isoformat(),
            "alert_date": decision["alert_date"].isoformat(),
            "status": decision["status"],
            "status_explanation": decision["explanation"],
        }
        analysis = analyse_license(license_facts)
    except AIConfigurationError:
        logger.error("AI analysis configuration is invalid or disabled.")
        raise HTTPException(
            status_code=500,
            detail="AI analysis is not configured correctly.",
        ) from None
    except AIServiceUnavailableError:
        raise HTTPException(
            status_code=503,
            detail="AI analysis service is unavailable.",
        ) from None
    except AITimeoutError:
        raise HTTPException(
            status_code=504,
            detail="AI analysis service timed out.",
        ) from None
    except AIInvalidResponseError:
        raise HTTPException(
            status_code=502,
            detail="AI analysis service returned an invalid response.",
        ) from None
    except Exception as exc:
        logger.error(
            "Unexpected AI analysis failure (%s).",
            type(exc).__name__,
        )
        raise HTTPException(
            status_code=500,
            detail="AI analysis failed unexpectedly.",
        ) from None

    model_name = settings.OLLAMA_MODEL.strip()
    analysis_text = json.dumps(
        analysis,
        ensure_ascii=False,
        allow_nan=False,
        separators=(",", ":"),
    )
    try:
        session.add(
            AIAnalysis(
                license_id=license_record.id,
                model_name=model_name,
                prompt_version=PROMPT_VERSION,
                analysis_text=analysis_text,
            )
        )
        session.commit()
    except SQLAlchemyError:
        session.rollback()
        logger.error("Could not persist validated AI analysis.")
        raise HTTPException(
            status_code=500,
            detail="AI analysis could not be saved.",
        ) from None

    return AnalysisResponse(
        success=True,
        license_id=license_record.id,
        model=model_name,
        analysis=analysis,
    )
