"""Validation of Copilot model output. The model reply is untrusted.

The reply must parse as one JSON object and validate against the operation's Pydantic schema.
Enumerated values (category, priority, confidence, ...) are checked against fixed lists,
citations are kept only when they name a documentation id actually provided, lists and strings
are bounded, and markup/links are neutralised. Anything that does not validate is rejected with
``CopilotOutputError`` and is never shown as a result.
"""
from __future__ import annotations

import json
import re
from typing import Any, Literal, Optional

from pydantic import BaseModel, ConfigDict, Field, ValidationError, ValidationInfo, field_validator


class CopilotOutputError(Exception):
    """The model reply could not be used (content-free message)."""


_FENCE_RE = re.compile(r"^```(?:json)?\s*|\s*```$", re.I)
_CTRL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
_TAG_RE = re.compile(r"(?i)<\s*/?\s*(script|iframe|object|embed|style|ticket|conversation|attachment|internal_notes|activity|documentation|text|system)\b[^>]*>")
_URL_RE = re.compile(r"https?://[^\s)\]>\"']+", re.I)


def _clean_text(value: Any, *, keep_newlines: bool = False) -> Any:
    if not isinstance(value, str):
        return value
    value = _CTRL_RE.sub("", value)
    value = _TAG_RE.sub("", value)
    # Absolute links are never trusted from the model (it could invent a phishing URL).
    value = _URL_RE.sub("[link removed]", value)
    if keep_newlines:
        value = re.sub(r"[ \t]+\n", "\n", value)
        value = re.sub(r"\n{3,}", "\n\n", value)
        return value.strip()
    return re.sub(r"\s+", " ", value).strip()


Str = str


class _Base(BaseModel):
    model_config = ConfigDict(extra="ignore", str_strip_whitespace=True)

    @field_validator("*", mode="before")
    @classmethod
    def _sanitize(cls, value: Any, info: ValidationInfo) -> Any:
        if isinstance(value, str):
            return _clean_text(value)
        if isinstance(value, list):
            # Over-long lists are trimmed to the field's limit instead of failing the whole reply.
            field = cls.model_fields.get(info.field_name or "")
            limit = next((getattr(m, "max_length", None) for m in (field.metadata if field else []) if getattr(m, "max_length", None)), None)
            items = [_clean_text(v) if isinstance(v, str) else v for v in value]
            return items[:limit] if limit else items
        return value


Confidence = Literal["low", "medium", "high"]
Priority = Literal["low", "medium", "high"]


# ---------------------------------------------------------------- summary
class SummaryOutput(_Base):
    summary: str = Field(min_length=1, max_length=900)
    original_problem: str = Field(min_length=1, max_length=600)
    key_history: list[Str] = Field(default_factory=list, max_length=12)
    attempted_steps: list[Str] = Field(default_factory=list, max_length=12)
    unresolved_issue: str = Field(default="", max_length=600)
    missing_information: list[Str] = Field(default_factory=list, max_length=12)
    status_note: str = Field(default="", max_length=400)


# ---------------------------------------------------------------- analysis
class Fact(_Base):
    statement: str = Field(min_length=1, max_length=400)
    source: Literal["customer", "support", "internal_note", "documentation", "ticket_metadata"] = "customer"


class Hypothesis(_Base):
    cause: str = Field(min_length=1, max_length=400)
    confidence: Confidence = "low"
    evidence: list[Str] = Field(default_factory=list, max_length=8)
    how_to_verify: str = Field(default="", max_length=400)


class AnalysisOutput(_Base):
    problem: str = Field(min_length=1, max_length=600)
    facts: list[Fact] = Field(default_factory=list, max_length=12)
    hypotheses: list[Hypothesis] = Field(default_factory=list, max_length=6)
    missing_information: list[Str] = Field(default_factory=list, max_length=12)
    admin_checks: list[Str] = Field(default_factory=list, max_length=12)
    troubleshooting_steps: list[Str] = Field(default_factory=list, max_length=12)
    recommended_solution: str = Field(default="", max_length=900)
    next_action: str = Field(default="", max_length=400)
    citations: list[Str] = Field(default_factory=list, max_length=8)


# ---------------------------------------------------------------- reply draft
class ReplyOutput(BaseModel):
    model_config = ConfigDict(extra="ignore", str_strip_whitespace=True)

    reply: str = Field(min_length=1, max_length=6000)
    language: str = Field(default="", max_length=40)
    citations: list[str] = Field(default_factory=list, max_length=8)
    asks_for_information: bool = False
    notes_for_agent: str = Field(default="", max_length=600)

    @field_validator("reply", mode="before")
    @classmethod
    def _reply(cls, value: Any) -> Any:
        return _clean_text(value, keep_newlines=True)

    @field_validator("language", "notes_for_agent", mode="before")
    @classmethod
    def _plain(cls, value: Any) -> Any:
        return _clean_text(value)


# ---------------------------------------------------------------- next steps
class Step(_Base):
    action: str = Field(min_length=1, max_length=300)
    reason: str = Field(default="", max_length=400)
    type: Literal["ask_customer", "verify", "investigate", "follow_documentation", "escalate", "update_ticket", "resolve"] = "investigate"
    priority: Priority = "medium"


class NextStepsOutput(_Base):
    steps: list[Step] = Field(min_length=1, max_length=10)
    citations: list[Str] = Field(default_factory=list, max_length=8)


# ---------------------------------------------------------------- classification
CATEGORIES = ("ask_ai", "technical", "billing", "broker", "live_trading", "backtest", "strategy", "other")
PRIORITIES = ("low", "medium", "high", "urgent")
CLASSES = ("technical", "billing", "account", "strategy", "backtest", "broker", "live_trading", "other")
TEAMS = ("general_support", "technical_support", "billing_team", "trading_desk", "engineering")


class _Choice(_Base):
    value: str = Field(min_length=1, max_length=40)
    reason: str = Field(default="", max_length=400)

    @field_validator("value", mode="before")
    @classmethod
    def _norm(cls, value: Any) -> Any:
        return str(value or "").strip().lower().replace(" ", "_").replace("-", "_")


class CategoryChoice(_Choice):
    value: Literal[CATEGORIES]  # type: ignore[valid-type]


class PriorityChoice(_Choice):
    value: Literal[PRIORITIES]  # type: ignore[valid-type]


class ClassChoice(_Choice):
    value: Literal[CLASSES]  # type: ignore[valid-type]


class TeamChoice(_Choice):
    value: Literal[TEAMS]  # type: ignore[valid-type]


class Escalation(_Base):
    required: bool = False
    reason: str = Field(default="", max_length=400)


class ClassificationOutput(_Base):
    category: CategoryChoice
    priority: PriorityChoice
    classification: ClassChoice
    escalation: Escalation = Field(default_factory=Escalation)
    recommended_team: Optional[TeamChoice] = None


# ---------------------------------------------------------------- sentiment
class Signal(_Base):
    type: Literal["frustration", "repeated_issue", "payment_problem", "production_impact", "repeat_contact", "churn_risk", "other"] = "other"
    evidence: str = Field(min_length=1, max_length=300)
    confidence: Confidence = "low"


class SentimentOutput(_Base):
    sentiment: Literal["positive", "neutral", "concerned", "frustrated", "angry"]
    urgency: Literal["low", "medium", "high", "critical"]
    signals: list[Signal] = Field(default_factory=list, max_length=8)
    summary: str = Field(default="", max_length=500)


# ---------------------------------------------------------------- translation
class TranslationOutput(BaseModel):
    model_config = ConfigDict(extra="ignore", str_strip_whitespace=True)

    translation: str = Field(min_length=1, max_length=8000)
    source_language: str = Field(default="", max_length=40)
    target_language: str = Field(default="", max_length=40)
    preserved_terms: list[str] = Field(default_factory=list, max_length=30)

    @field_validator("translation", mode="before")
    @classmethod
    def _text(cls, value: Any) -> Any:
        return _clean_text(value, keep_newlines=True)


OUTPUT_MODELS: dict[str, type[BaseModel]] = {
    "ticket_summary": SummaryOutput,
    "issue_analysis": AnalysisOutput,
    "reply_generation": ReplyOutput,
    "next_steps": NextStepsOutput,
    "ticket_classification": ClassificationOutput,
    "sentiment_analysis": SentimentOutput,
    "translation": TranslationOutput,
}


def _extract_json(raw: str) -> Any:
    text = _FENCE_RE.sub("", (raw or "").strip())
    start, end = text.find("{"), text.rfind("}")
    if start < 0 or end <= start:
        raise CopilotOutputError("The AI reply did not contain a JSON object.")
    try:
        return json.loads(text[start : end + 1])
    except (ValueError, TypeError):
        raise CopilotOutputError("The AI reply was not valid JSON.") from None


def parse_output(operation: str, raw: str, valid_citations: set[str]) -> dict[str, Any]:
    """Validated, sanitised result dict. Unknown citations are dropped (and counted)."""
    data = _extract_json(raw)
    if not isinstance(data, dict):
        raise CopilotOutputError("The AI reply was not a JSON object.")
    model = OUTPUT_MODELS[operation]
    try:
        parsed = model.model_validate(data)
    except ValidationError as exc:
        fields = sorted({".".join(str(p) for p in err.get("loc", ())[:2]) for err in exc.errors()})[:5]
        raise CopilotOutputError("The AI reply was incomplete or invalid" + (f" ({', '.join(fields)})." if fields else ".")) from None
    result = parsed.model_dump()
    if "citations" in result:
        cited = [str(c).strip().upper() for c in result.get("citations") or []]
        kept = [c for c in dict.fromkeys(cited) if c in valid_citations]
        result["citations"] = kept
        result["dropped_citations"] = len(cited) - len(kept)
    return result
