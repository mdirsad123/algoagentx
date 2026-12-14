"""Task-local order deadline, shared by broker adapters without sharing clients."""
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import datetime, timezone
import os
import time


def risk_snapshot_max_age_seconds() -> float:
    """How old the account's verified balance/equity may be when its order is sent (bounded 10-60 s).

    The age is counted from the LAST verified read (confirm_account_state). Requests of all accounts share
    one paced broker quota and a 429 pauses them for several seconds, so a shorter limit rejected healthy
    follower orders whenever several accounts traded the same signal.
    """
    try:
        return max(10.0, min(60.0, float(os.getenv('LIVE_COPY_RISK_SNAPSHOT_MAX_AGE_SECONDS', '30'))))
    except ValueError:
        return 30.0


@dataclass
class OrderRequestContext:
    deadline: float
    signal_id: str
    account_id: str
    primary_completed_at: float
    metrics: dict = field(default_factory=dict)

    def check(self):
        if time.time() >= self.deadline:
            raise TimeoutError('Fresh signal execution deadline expired; no catch-up order permitted')

    def mark_submission(self):
        self.check()
        verified = self.metrics.get('risk_verified_at_epoch')
        if verified is not None and time.time() - verified > risk_snapshot_max_age_seconds():
            raise TimeoutError('Account risk snapshot aged during submission wait; new entry blocked')
        now = time.time()
        self.metrics.update(submitted_at=datetime.now(timezone.utc).isoformat(),
                            primary_to_submission_ms=round((now - self.primary_completed_at) * 1000, 3))


order_request_context: ContextVar[OrderRequestContext | None] = ContextVar('order_request_context', default=None)
broker_read_context: ContextVar[dict | None] = ContextVar('broker_read_context', default=None)

# Background account sync only: broker reads already made for this account, shared by the syncs that run one
# after the other (an account can follow several primaries). Never consulted while an order is executing.
sync_read_memo: ContextVar[dict | None] = ContextVar('sync_read_memo', default=None)


def check_order_deadline():
    context = order_request_context.get()
    if context is not None:
        context.check()


def confirm_account_state():
    """The executing account's positions, balance and equity were just verified at the broker."""
    context = order_request_context.get()
    if context is not None:
        context.metrics['risk_verified_at_epoch'] = time.time()


def mark_order_submission():
    context = order_request_context.get()
    if context is not None:
        context.mark_submission()