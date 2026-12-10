from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any, Optional


@dataclass
class BrokerConnectionResult:
    connected: bool
    message: str
    account_login: Optional[str] = None
    server: Optional[str] = None
    balance: Optional[Decimal] = None
    equity: Optional[Decimal] = None
    currency: Optional[str] = None
    raw: dict[str, Any] = field(default_factory=dict)


@dataclass
class BrokerOrderRequest:
    symbol: str
    side: str
    qty: Decimal
    order_type: str = "MARKET"
    price: Optional[Decimal] = None
    stop_loss: Optional[Decimal] = None
    target: Optional[Decimal] = None
    deviation: int = 20
    comment: str = "AlgoAgentX Demo"
    max_lot: Optional[Decimal] = None
    product_type: Optional[str] = None
    order_variety: Optional[str] = None
    instrument_key: Optional[str] = None
    tag: Optional[str] = None
    idempotency_key: Optional[str] = None
    # Copy execution metadata is intentionally optional so every existing
    # broker adapter keeps the exact same call contract.  The MT5 Agent uses
    # this only to translate source-account SL/TP distances to the target
    # terminal's live market price during cross-account copy execution.
    is_copy_execution: bool = False
    source_broker_code: Optional[str] = None


@dataclass
class BrokerOrderResult:
    success: bool
    status: str
    message: str
    broker_order_id: Optional[str] = None
    executed_price: Optional[Decimal] = None
    raw_response: dict[str, Any] = field(default_factory=dict)


class BrokerAdapter:
    async def test_connection(self) -> BrokerConnectionResult:
        raise NotImplementedError

    async def get_account_info(self) -> dict[str, Any]:
        raise NotImplementedError

    async def get_quote(self, symbol: str) -> dict[str, Any]:
        raise NotImplementedError

    async def place_market_order(self, order_request: BrokerOrderRequest) -> BrokerOrderResult:
        raise NotImplementedError

    async def close_position(self, position_id_or_symbol: str, side: str, qty: Decimal) -> BrokerOrderResult:
        raise NotImplementedError

    async def cancel_order(self, order_id: str) -> BrokerOrderResult:
        """Cancel one pending order by broker order id. Providers without verified semantics do not override."""
        raise NotImplementedError

    def protection_execution_enabled(self) -> bool:
        """True only if this adapter may send close/cancel requests (deployment safety gates)."""
        return False

    async def get_positions(self, symbol: str | None = None) -> list[dict[str, Any]]:
        raise NotImplementedError

    async def get_orders(self) -> list[dict[str, Any]]:
        raise NotImplementedError

    async def get_rates(self, symbol: str, timeframe: str, count: int = 300) -> list[dict[str, Any]]:
        raise NotImplementedError

    async def get_symbols(self, query: str | None = None, limit: int = 200) -> list[dict[str, Any]]:
        return []
