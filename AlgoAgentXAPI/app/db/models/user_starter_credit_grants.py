"""One row per user recording the one-time free starter credit grant (Phase E).

The primary key on ``user_id`` is the idempotency guarantee: a user can receive
the starter allocation at most once, whichever path (email signup, Google
signup, admin-created account, first FREE plan activation) reaches it first.
Concurrent attempts race on the PK insert and only one wins.

``amount`` = 0 rows mark users who already consumed a FREE allocation through
the legacy FREE-subscription path, so they are not granted a second time.
"""
from sqlalchemy import Column, DateTime, ForeignKey, Integer, String, func
from sqlalchemy.dialects.postgresql import UUID as PG_UUID

from ..base import Base


class UserStarterCreditGrant(Base):
    __tablename__ = "user_starter_credit_grants"

    user_id = Column(PG_UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), primary_key=True)
    amount = Column(Integer, nullable=False, default=0)
    source = Column(String(32), nullable=False)
    plan_id = Column(PG_UUID(as_uuid=True), nullable=True)
    credit_transaction_id = Column(String(36), nullable=True)
    granted_by = Column(String(36), nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)
