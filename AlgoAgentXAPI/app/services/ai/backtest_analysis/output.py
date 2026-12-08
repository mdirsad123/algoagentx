"""Structured AI output for backtest analysis: schema, parsing and evidence verification (Phase 4).

The model's reply is untrusted. It is parsed as JSON, validated with Pydantic and then every
finding's evidence is checked against the deterministic ``facts`` the server computed:

* each evidence item must cite an existing fact key, and its value must match that fact;
* a finding with no evidence, an unknown key or a wrong value is dropped (it would rest on an
  invented or misread number), and the number of dropped items is reported;
* cited values are replaced with the server's canonical value;
* confidence is capped by sample size, and the server's own sample-size warnings always appear.

Suggestions are framed as hypotheses to test; a fixed disclaimer is attached server-side.
"""
from __future__ import annotations

import json
import re
from typing import Any, Literal, Optional, Union

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator

DISCLAIMER = (
    "AI-generated analysis of simulated backtest results. Findings are hypotheses to test, not guaranteed "
    "improvements, financial advice or live-trading instructions. Past backtest performance does not "
    "predict future results. Validate any change with new backtests (including out-of-sample data) before use."
)

_CONFIDENCE_ORDER = {"low": 0, "medium": 1, "high": 2}


class AnalysisOutputError(Exception):
    """The model's reply could not be used (safe, content-free message)."""


def _clean(value: Any) -> Any:
    return re.sub(r"\s+", " ", value).strip() if isinstance(value, str) else value


class _Base(BaseModel):
    model_config = ConfigDict(extra="ignore", str_strip_whitespace=True)

    @model_validator(mode="before")
    @classmethod
    def _collapse_whitespace(cls, data: Any) -> Any:
        return {key: _clean(value) for key, value in data.items()} if isinstance(data, dict) else data


class Evidence(_Base):
    metric: str = Field(min_length=1, max_length=80)
    value: Union[float, int, str, bool, None] = None


class Finding(_Base):
    title: str = Field(min_length=1, max_length=140)
    detail: str = Field(min_length=1, max_length=700)
    evidence: list[Evidence] = Field(min_length=1, max_length=6)


class Weakness(Finding):
    impact: Literal["high", "medium", "low"] = "medium"


class Pattern(Finding):
    affected_trades: Optional[int] = Field(default=None, ge=0)


class Experiment(_Base):
    rank: int = Field(ge=1, le=20)
    hypothesis: str = Field(min_length=1, max_length=400)
    change_to_test: str = Field(min_length=1, max_length=400)
    rationale: str = Field(min_length=1, max_length=600)
    evidence: list[Evidence] = Field(min_length=1, max_length=6)
    how_to_test: str = Field(min_length=1, max_length=500)
    success_criteria: str = Field(min_length=1, max_length=400)
    risks: str = Field(default="", max_length=400)


class AnalysisOutput(_Base):
    summary: str = Field(min_length=1, max_length=900)
    strengths: list[Finding] = Field(default_factory=list, max_length=6)
    weaknesses: list[Weakness] = Field(default_factory=list, max_length=6)
    worst_patterns: list[Pattern] = Field(default_factory=list, max_length=5)
    improvement_experiments: list[Experiment] = Field(default_factory=list, max_length=6)
    confidence: Literal["low", "medium", "high"]
    confidence_reason: str = Field(min_length=1, max_length=500)
    sample_size_warnings: list[str] = Field(default_factory=list, max_length=6)
    validation_plan: list[str] = Field(default_factory=list, max_length=8)
    data_gaps: list[str] = Field(default_factory=list, max_length=6)

    @field_validator("sample_size_warnings", "validation_plan", "data_gaps", mode="before")
    @classmethod
    def _short_strings(cls, value: Any) -> Any:
        if not isinstance(value, list):
            return value
        return [str(_clean(item))[:400] for item in value if isinstance(item, (str, int, float)) and str(item).strip()]

    @field_validator("confidence", mode="before")
    @classmethod
    def _lower(cls, value: Any) -> Any:
        return value.strip().lower() if isinstance(value, str) else value


# ------------------------------------------------------------------ parsing

def extract_json(text: str) -> dict[str, Any]:
    """The first JSON object in the reply (tolerates code fences / leading prose)."""
    raw = (text or "").strip()
    fenced = re.search(r"```(?:json)?\s*(\{.*\})\s*```", raw, re.DOTALL)
    if fenced:
        raw = fenced.group(1)
    start, end = raw.find("{"), raw.rfind("}")
    if start < 0 or end <= start:
        raise AnalysisOutputError("no_json")
    try:
        data = json.loads(raw[start : end + 1])
    except json.JSONDecodeError:
        raise AnalysisOutputError("invalid_json") from None
    if not isinstance(data, dict):
        raise AnalysisOutputError("invalid_json")
    return data


def _matches(cited: Any, actual: Any) -> bool:
    if cited is None:
        return True  # key-only citation: the server fills in the real value
    if isinstance(actual, bool) or isinstance(cited, bool):
        return str(cited).strip().lower() == str(actual).strip().lower()
    if isinstance(actual, (int, float)):
        try:
            cited_number = float(str(cited).replace(",", "").replace("%", "").strip())
        except ValueError:
            return False
        tolerance = max(0.011, abs(float(actual)) * 0.01)
        return abs(cited_number - float(actual)) <= tolerance
    return str(cited).strip().casefold() == str(actual).strip().casefold()


def _verify(items: list, facts: dict[str, Any]) -> tuple[list[dict[str, Any]], int]:
    kept, dropped = [], 0
    for item in items:
        evidence = []
        valid = True
        for ev in item.evidence:
            key = ev.metric.strip()
            if key not in facts or not _matches(ev.value, facts[key]):
                valid = False
                break
            evidence.append({"metric": key, "value": facts[key]})
        if not valid:
            dropped += 1
            continue
        data = item.model_dump()
        data["evidence"] = evidence
        kept.append(data)
    return kept, dropped


def validate_analysis(text: str, facts: dict[str, Any], sample: dict[str, Any]) -> dict[str, Any]:
    """Parse, validate and evidence-check the model reply; returns the analysis to persist."""
    data = extract_json(text)
    try:
        output = AnalysisOutput.model_validate(data)
    except ValidationError:
        raise AnalysisOutputError("schema_mismatch") from None

    strengths, d1 = _verify(output.strengths, facts)
    weaknesses, d2 = _verify(output.weaknesses, facts)
    patterns, d3 = _verify(output.worst_patterns, facts)
    experiments, d4 = _verify(sorted(output.improvement_experiments, key=lambda e: e.rank), facts)
    dropped = d1 + d2 + d3 + d4
    submitted = len(output.strengths) + len(output.weaknesses) + len(output.worst_patterns) + len(output.improvement_experiments)
    if submitted and dropped == submitted:
        raise AnalysisOutputError("no_verifiable_findings")
    if not submitted:
        raise AnalysisOutputError("empty_analysis")
    for index, experiment in enumerate(experiments, start=1):
        experiment["rank"] = index

    confidence = output.confidence
    cap = sample.get("confidence_cap", "low")
    if _CONFIDENCE_ORDER[confidence] > _CONFIDENCE_ORDER.get(cap, 0):
        confidence = cap

    server_warnings = list(sample.get("warnings") or [])
    model_warnings = [w for w in output.sample_size_warnings if w not in server_warnings]

    return {
        "summary": output.summary,
        "strengths": strengths,
        "weaknesses": weaknesses,
        "worst_patterns": patterns,
        "improvement_experiments": experiments,
        "confidence": confidence,
        "confidence_reason": output.confidence_reason,
        "model_confidence": output.confidence,
        "sample_size": {
            "level": sample.get("level"),
            "trade_count": sample.get("trade_count"),
            "insufficient": sample.get("level") in {"too_small", "insufficient"},
            "warnings": server_warnings + model_warnings[:3],
        },
        "validation_plan": output.validation_plan,
        "data_gaps": output.data_gaps,
        "verification": {"items_submitted": submitted, "items_dropped_unverified": dropped},
        "disclaimer": DISCLAIMER,
    }
