from __future__ import annotations

from datetime import datetime
from typing import Any, Optional

from pydantic import BaseModel, ConfigDict, Field


class StrategyBase(BaseModel):
    name: str = Field(..., min_length=2, max_length=255)
    description: Optional[str] = None
    parameters: Optional[dict[str, Any]] = None
    visibility: Optional[str] = "PRIVATE"


class StrategyCreate(StrategyBase):
    created_by: Optional[str] = None


class StrategyResponse(StrategyBase):
    id: str
    created_by: Optional[str] = None
    source_request_id: Optional[str] = None
    published_by: Optional[str] = None
    created_at: datetime
    updated_at: Optional[datetime] = None

    strategy_type: Optional[str] = None
    market: Optional[str] = None
    timeframe: Optional[str] = None

    winRate: Optional[float] = None
    sharpeRatio: Optional[float] = None
    totalTrades: Optional[int] = None
    maxDrawdown: Optional[float] = None
    profitFactor: Optional[float] = None
    creatorName: Optional[str] = None

    model_config = ConfigDict(from_attributes=True)


# backward-compatible names used by app/schemas/__init__.py
Strategy = StrategyResponse
StrategyTemplateResponse = StrategyResponse
StrategyMyResponse = StrategyResponse

# --------------------------------------------------------------------------- user-authored (Phase C)

from typing import Literal  # noqa: E402

from pydantic import field_validator  # noqa: E402

CreationMethodLiteral = Literal["INDICATOR_BUILDER", "PYTHON_EDITOR", "PYTHON_UPLOAD"]
_ScalarParam = float | int | str | bool | None


class UserStrategyContent(BaseModel):
    """Executable content. Any change invalidates the previous verification."""
    creation_method: CreationMethodLiteral
    source_code: str = Field(..., max_length=1024 * 1024)
    strategy_params: dict[str, _ScalarParam] = Field(default_factory=dict)
    builder: Optional[dict[str, Any]] = None
    source_file_name: Optional[str] = Field(default=None, max_length=255)
    default_runtime_config: Optional[dict[str, Any]] = None

    @field_validator("source_code")
    @classmethod
    def _source_size(cls, value: str) -> str:
        if len(value.encode("utf-8")) > 1024 * 1024:
            raise ValueError("source_code exceeds 1 MiB")
        if "\x00" in value:
            raise ValueError("source_code must be text")
        return value

    @field_validator("strategy_params")
    @classmethod
    def _params_size(cls, value: dict) -> dict:
        if len(value) > 100:
            raise ValueError("at most 100 strategy parameters")
        for key in value:
            if not key.isidentifier() or len(key) > 64:
                raise ValueError(f"invalid parameter name {key!r}")
        return value

    @field_validator("source_file_name")
    @classmethod
    def _py_name(cls, value: Optional[str]) -> Optional[str]:
        if value is None:
            return None
        name = value.replace("\\", "/").rsplit("/", 1)[-1].strip()
        if not name.lower().endswith(".py"):
            raise ValueError("source_file_name must be a .py file name")
        return name


class UserStrategyMetadata(BaseModel):
    name: str = Field(..., min_length=2, max_length=255)
    description: Optional[str] = Field(default=None, max_length=5000)
    strategy_type: Optional[str] = Field(default=None, max_length=100)
    market: Optional[str] = Field(default=None, max_length=100)
    timeframe: Optional[str] = Field(default=None, max_length=50)


class UserStrategyCreate(UserStrategyMetadata, UserStrategyContent):
    model_config = ConfigDict(extra="forbid")


class UserStrategyUpdate(BaseModel):
    """Partial update. Send `content` to replace executable content (all content fields together)."""
    model_config = ConfigDict(extra="forbid")

    name: Optional[str] = Field(default=None, min_length=2, max_length=255)
    description: Optional[str] = Field(default=None, max_length=5000)
    strategy_type: Optional[str] = Field(default=None, max_length=100)
    market: Optional[str] = Field(default=None, max_length=100)
    timeframe: Optional[str] = Field(default=None, max_length=50)
    content: Optional[UserStrategyContent] = None
