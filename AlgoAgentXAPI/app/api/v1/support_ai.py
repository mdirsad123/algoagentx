"""Support AI assistant API (Phase 6). Mounted at /api/v1/support-ai.

Every endpoint requires an authenticated user and only ever touches that user's own
conversations (404 otherwise, including for admins: there is no admin read path, so
assistant conversations stay private unless the user escalates them to a ticket).
"""
from __future__ import annotations

from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.dependencies import get_current_user, get_db, require_feature
from app.schemas.support_ai import (
    SupportAIConversationCreate,
    SupportAIEscalateRequest,
    SupportAIFeedbackRequest,
    SupportAIMessageCreate,
)
from app.services.ai.providers import ProviderRouter, get_provider_router
from app.services.ai.support.knowledge_base import KnowledgeBase, get_knowledge_base
from app.services.ai.support.service import SupportAIService, conversation_payload
from app.utils.api_response import success_response

router = APIRouter()


async def get_support_knowledge_base(
    db: AsyncSession = Depends(get_db),
    base: KnowledgeBase = Depends(get_knowledge_base),
) -> KnowledgeBase:
    """Curated files + PUBLISHED knowledge-base articles (AS-4); the file KB alone if unavailable."""
    from app.services.support_kb.retrieval import combined_knowledge_base

    return await combined_knowledge_base(db, base)


def get_support_ai_service(
    db: AsyncSession = Depends(get_db),
    provider_router: ProviderRouter = Depends(get_provider_router),
    knowledge_base: KnowledgeBase = Depends(get_support_knowledge_base),
) -> SupportAIService:
    return SupportAIService(db, provider_router, knowledge_base)


@router.get("/status")
async def assistant_status(
    current_user: dict = Depends(get_current_user),
    service: SupportAIService = Depends(get_support_ai_service),
):
    """Availability and today's remaining quota. Never calls an AI provider."""
    return success_response(await service.status(str(current_user["user_id"])))


@router.get("/conversations")
async def list_conversations(
    skip: int = Query(0, ge=0),
    limit: int = Query(20, ge=1, le=100),
    current_user: dict = Depends(get_current_user),
    service: SupportAIService = Depends(get_support_ai_service),
):
    items, total = await service.list_conversations(str(current_user["user_id"]), skip=skip, limit=limit)
    return success_response({"items": [conversation_payload(c) for c in items], "total": total, "skip": skip, "limit": limit})


@router.post("/conversations", status_code=status.HTTP_201_CREATED, dependencies=[Depends(require_feature("support_ai"))])
async def create_conversation(
    payload: SupportAIConversationCreate,
    current_user: dict = Depends(get_current_user),
    service: SupportAIService = Depends(get_support_ai_service),
):
    user_id = str(current_user["user_id"])
    conv = await service.create_conversation(user_id, title=payload.title)
    conv_id = conv.id
    await service.db.commit()
    if payload.message:
        result = await service.send_message(conv_id, user_id, payload.message)
        return success_response(result, "Conversation created")
    await service.db.refresh(conv)
    return success_response({"conversation": conversation_payload(conv, messages=[])}, "Conversation created")


@router.get("/conversations/{conversation_id}")
async def get_conversation(
    conversation_id: UUID,
    current_user: dict = Depends(get_current_user),
    service: SupportAIService = Depends(get_support_ai_service),
):
    conv = await service.get_owned_conversation(conversation_id, str(current_user["user_id"]))
    messages = await service.list_messages(conv)
    return success_response(conversation_payload(conv, messages=messages))


@router.post("/conversations/{conversation_id}/messages", status_code=status.HTTP_201_CREATED, dependencies=[Depends(require_feature("support_ai"))])
async def send_message(
    conversation_id: UUID,
    payload: SupportAIMessageCreate,
    current_user: dict = Depends(get_current_user),
    service: SupportAIService = Depends(get_support_ai_service),
):
    result = await service.send_message(conversation_id, str(current_user["user_id"]), payload.message)
    return success_response(result)


@router.post("/conversations/{conversation_id}/escalate", status_code=status.HTTP_201_CREATED)
async def escalate_conversation(
    conversation_id: UUID,
    payload: SupportAIEscalateRequest,
    current_user: dict = Depends(get_current_user),
    service: SupportAIService = Depends(get_support_ai_service),
):
    result = await service.escalate(
        conversation_id,
        str(current_user["user_id"]),
        consent=payload.consent,
        subject=payload.subject,
        note=payload.note,
        include_transcript=payload.include_transcript,
        category=payload.category,
    )
    return success_response(result, "Support ticket created" if result["created"] else "Conversation was already escalated")


@router.get("/conversations/{conversation_id}/escalation-preview")
async def escalation_preview(
    conversation_id: UUID,
    current_user: dict = Depends(get_current_user),
    service: SupportAIService = Depends(get_support_ai_service),
):
    """The exact summary escalation would add to the ticket (shown before the user consents)."""
    return success_response(await service.escalation_preview(conversation_id, str(current_user["user_id"])))


@router.put("/conversations/{conversation_id}/messages/{message_id}/feedback")
async def set_message_feedback(
    conversation_id: UUID,
    message_id: UUID,
    payload: SupportAIFeedbackRequest,
    current_user: dict = Depends(get_current_user),
    service: SupportAIService = Depends(get_support_ai_service),
):
    result = await service.set_feedback(conversation_id, message_id, str(current_user["user_id"]), payload.rating)
    return success_response(result, "Thanks for the feedback")


@router.delete("/conversations/{conversation_id}")
async def delete_conversation(
    conversation_id: UUID,
    current_user: dict = Depends(get_current_user),
    service: SupportAIService = Depends(get_support_ai_service),
):
    await service.delete_conversation(conversation_id, str(current_user["user_id"]))
    return success_response({"id": str(conversation_id), "deleted": True}, "Conversation deleted")


@router.get("/articles/{article_id:path}")
async def get_article(
    article_id: str,
    current_user: dict = Depends(get_current_user),
    knowledge_base: KnowledgeBase = Depends(get_support_knowledge_base),
):
    """Full text of a knowledge-base source referenced by an answer (approved content only)."""
    article = knowledge_base.get(article_id)
    if article is None:
        raise HTTPException(status_code=404, detail="Article not found")
    return success_response(dict(article.reference(), body=article.body, source=article.source))
