from __future__ import annotations

from typing import Literal, Optional

from pydantic import BaseModel, ConfigDict, Field


class SupportAIConversationCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    title: Optional[str] = Field(default=None, max_length=120)
    # Optional first question: answered in the same request.
    message: Optional[str] = Field(default=None, max_length=8000)


class SupportAIMessageCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    # Hard schema cap; the configurable SUPPORT_AI_MAX_INPUT_CHARS is enforced by the service.
    message: str = Field(..., min_length=1, max_length=8000)


class SupportAIEscalateRequest(BaseModel):
    """Escalation to a human creates a SupportTicket and therefore needs explicit consent."""

    model_config = ConfigDict(extra="forbid")

    consent: bool = Field(..., description="Must be true: the user agrees to share this conversation with support staff")
    # Shares a concise conversation summary (not the full transcript) with the ticket.
    include_transcript: bool = True
    category: Optional[str] = Field(default=None, max_length=50)
    subject: Optional[str] = Field(default=None, max_length=255)
    note: Optional[str] = Field(default=None, max_length=8000)


class SupportAIFeedbackRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    rating: Optional[Literal["helpful", "not_helpful"]] = None
