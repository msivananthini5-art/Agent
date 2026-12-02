"""Constrained AI copy generation grounded in deterministic database facts."""

import json
import re
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from app.ai.ollama_client import AIInvalidResponseError, ask_ai_with_system


_EMAIL_SYSTEM_PROMPT = (
    "Write professional, concise manager-facing license-expiry email copy. "
    "Return only JSON with subject and introduction string fields. The backend "
    "will append the verified database records. Do not include employee names, "
    "IDs, license names, dates, counts, recipients, or any factual detail in "
    "either field. Do not add CC or BCC."
)
_FORECAST_SYSTEM_PROMPT = (
    "Summarize monthly license workload using only the supplied known expiry "
    "counts. Return JSON with one summary field, using exactly one of these "
    "values: 'no upcoming expiries', 'workload concentrated in one month', "
    "or 'workload distributed across months'. Do not invent dates, employees, "
    "or predictions."
)


class ManagerEmailCopy(BaseModel):
    model_config = ConfigDict(extra="forbid")

    subject: str = Field(min_length=5, max_length=120)
    introduction: str = Field(min_length=10, max_length=400)


class ForecastSummary(BaseModel):
    model_config = ConfigDict(extra="forbid")

    summary: Literal[
        "no upcoming expiries",
        "workload concentrated in one month",
        "workload distributed across months",
    ]


def _validated_json_model(model: type[BaseModel], content: str) -> BaseModel:
    try:
        return model.model_validate_json(content)
    except ValidationError as exc:
        raise AIInvalidResponseError(
            "AI generated content that did not match the required format."
        ) from exc


def generate_manager_email_copy(
    records: list[dict[str, object]],
) -> ManagerEmailCopy:
    prompt = json.dumps(
        {
            "task": (
                "Write a concise, generic license-expiry reminder subject and "
                "introduction. Do not include dates, numbers, employee details, "
                "license details, or recipient information."
            ),
        }
    )
    generated = _validated_json_model(
        ManagerEmailCopy,
        ask_ai_with_system(prompt, _EMAIL_SYSTEM_PROMPT),
    )
    if not isinstance(generated, ManagerEmailCopy):
        raise AIInvalidResponseError("AI email copy was invalid.")

    copy_text = f"{generated.subject} {generated.introduction}"
    if re.search(r"\d|@", copy_text):
        raise AIInvalidResponseError(
            "AI email copy contained unverified numeric or address details."
        )
    normalized_copy = copy_text.casefold()
    factual_strings = [
        str(value).strip().casefold()
        for record in records
        for value in (
            record.get("employee_id"),
            record.get("employee_name"),
            record.get("department"),
            record.get("license_name"),
        )
        if value
    ]
    if any(value and value in normalized_copy for value in factual_strings):
        raise AIInvalidResponseError(
            "AI email copy repeated record details outside the verified table."
        )
    return generated


def generate_forecast_summary(
    monthly_counts: list[int],
) -> ForecastSummary:
    total = sum(monthly_counts)
    if total == 0:
        expected = "no upcoming expiries"
    elif max(monthly_counts, default=0) / total >= 0.6:
        expected = "workload concentrated in one month"
    else:
        expected = "workload distributed across months"

    prompt = json.dumps(
        {
            "monthly_known_expiry_counts": monthly_counts,
            "expected_summary_category": expected,
        }
    )
    generated = _validated_json_model(
        ForecastSummary,
        ask_ai_with_system(prompt, _FORECAST_SYSTEM_PROMPT),
    )
    if not isinstance(generated, ForecastSummary) or generated.summary != expected:
        raise AIInvalidResponseError(
            "AI forecast summary did not match the deterministic expiry counts."
        )
    return generated
