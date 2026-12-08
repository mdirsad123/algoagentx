"""AlgoAgentX Support AI assistant (Phase 6): grounded answers from the approved knowledge base."""
from .knowledge_base import KnowledgeBase, get_knowledge_base
from .service import SupportAIService, purge_expired_conversations

__all__ = ["KnowledgeBase", "SupportAIService", "get_knowledge_base", "purge_expired_conversations"]
