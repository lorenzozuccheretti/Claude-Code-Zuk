"""The contract between the LLM and the rest of the pipeline."""

from __future__ import annotations

import re
from datetime import date
from typing import Any, Literal

from pydantic import BaseModel, Field, field_validator

Category = Literal["NOVITA", "DISMISSIONE_EOL", "LICENSING_AI"]
Urgency = Literal["ALTO", "MEDIO", "BASSO"]
DateConfidence = Literal["confirmed", "estimated", "tbd"]

CATEGORY_LABEL = {"NOVITA": "NOVITÀ", "DISMISSIONE_EOL": "DISMISSIONE / EOL", "LICENSING_AI": "LICENSING / AI"}


def slugify(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")[:80]


class RetirementInfo(BaseModel):
    feature_name: str = Field(min_length=2)
    product_area: str | None = None
    retirement_date: date | None = None
    enforcement_date: date | None = None
    date_confidence: DateConfidence = "tbd"
    impact: str | None = None
    migration_path: str | None = None

    @property
    def feature_key(self) -> str:
        return slugify(self.feature_name)


class ItemAnalysis(BaseModel):
    id: int
    relevant: bool
    category: Category
    urgency: Urgency
    relevance_score: int = Field(ge=0, le=100)
    title_it: str = Field(min_length=3, max_length=200)
    executive_summary: str = Field(min_length=10, max_length=900)
    action_item: str = Field(min_length=5, max_length=600)
    products: list[str] = Field(default_factory=list, max_length=8)
    needs_verification: bool = False
    retirement: RetirementInfo | None = None

    @field_validator("retirement", mode="before")
    @classmethod
    def _empty_retirement_is_none(cls, v: Any) -> Any:
        if isinstance(v, dict) and not (v.get("feature_name") or "").strip():
            return None
        return v


class BatchAnalysis(BaseModel):
    items: list[ItemAnalysis]


def _nullable(schema: dict[str, Any]) -> dict[str, Any]:
    return {"anyOf": [schema, {"type": "null"}]}


def _obj(props: dict[str, Any]) -> dict[str, Any]:
    # Strict structured-output rules: every property required, nothing extra.
    return {"type": "object", "properties": props, "required": list(props), "additionalProperties": False}


_DATE = {"type": "string", "description": "ISO date YYYY-MM-DD"}

RESPONSE_SCHEMA: dict[str, Any] = _obj(
    {
        "items": {
            "type": "array",
            "items": _obj(
                {
                    "id": {"type": "integer"},
                    "relevant": {"type": "boolean"},
                    "category": {"type": "string", "enum": ["NOVITA", "DISMISSIONE_EOL", "LICENSING_AI"]},
                    "urgency": {"type": "string", "enum": ["ALTO", "MEDIO", "BASSO"]},
                    "relevance_score": {"type": "integer"},
                    "title_it": {"type": "string"},
                    "executive_summary": {"type": "string"},
                    "action_item": {"type": "string"},
                    "products": {"type": "array", "items": {"type": "string"}},
                    "needs_verification": {"type": "boolean"},
                    "retirement": _nullable(
                        _obj(
                            {
                                "feature_name": {"type": "string"},
                                "product_area": _nullable({"type": "string"}),
                                "retirement_date": _nullable(_DATE),
                                "enforcement_date": _nullable(_DATE),
                                "date_confidence": {"type": "string", "enum": ["confirmed", "estimated", "tbd"]},
                                "impact": _nullable({"type": "string"}),
                                "migration_path": _nullable({"type": "string"}),
                            }
                        )
                    ),
                }
            ),
        }
    }
)
