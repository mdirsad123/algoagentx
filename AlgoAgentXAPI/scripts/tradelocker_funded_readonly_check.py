"""READ-ONLY TradeLocker Funded V1 verification for ONE designated DEMO broker account.

    docker exec -i <api container> python - <broker_account_uuid> < scripts/tradelocker_funded_readonly_check.py
    (or: python scripts/tradelocker_funded_readonly_check.py <broker_account_uuid>)

Only GET requests: /state, /positions, /orders, /ordersHistory (last 2 days), instruments and
instrument details. Never places, modifies, cancels or closes anything. Refuses non-TradeLocker and
non-DEMO accounts. Never prints credentials, tokens, account ids or HTTP bodies; it prints shapes,
counts, the funded normalization next to the raw fields it used, and the answers still open:
  * does sum(position unrealizedPl) match openGrossPnL (gross) or openNetPnL (net of fees)?
  * which order status words does this account actually return (active vs history)?
  * do XAUUSD / NAS100 broker details match the platform instrument master?
Writes nothing (READ ONLY transaction).
"""
import asyncio
import json
import logging
import sys
from collections import Counter
from decimal import Decimal
from uuid import UUID

from sqlalchemy import select, text


def _d(value):
    try:
        return Decimal(str(value))
    except Exception:
        return None


async def main(broker_account_id: str, symbols=("XAUUSD", "NAS100")):
    from app.db.models import BrokerAccount
    from app.db.session import async_session
    from app.services.brokers.factory import get_broker_adapter, get_broker_code
    from app.services.live.funded_broker_exposure import normalize_tradelocker
    from app.services.live.funded_execution_service import check_tradelocker_contract
    from app.services.live.funded_exposure_math import load_instrument_spec

    logging.disable(logging.CRITICAL)
    out: dict = {}
    async with async_session() as db:
        await db.execute(text("SET TRANSACTION READ ONLY"))
        broker = (await db.execute(select(BrokerAccount).where(BrokerAccount.id == UUID(broker_account_id)))).scalar_one()
        if get_broker_code(broker) != "TRADELOCKER":
            raise SystemExit("Not a TradeLocker account: refused")
        adapter = get_broker_adapter(broker, db)
        if adapter.environment != "demo" or str(getattr(broker, "mode", "") or "DEMO").upper() == "LIVE":
            raise SystemExit("Not a DEMO TradeLocker account: refused (read-only checks run on DEMO only)")
        stage = "state"
        try:
            info = await adapter.get_account_info()
            state = info.get("state") or {}
            out["account"] = {"currency": info.get("currency"), "balance": str(info.get("balance")),
                              "equity_column": info.get("equity"), "account_equity": str(info.get("account_equity")),
                              "open_gross_pnl": str(info.get("open_gross_pnl")), "open_net_pnl": str(info.get("open_net_pnl")),
                              "state_columns": sorted(state)}
            stage = "positions"
            positions = await adapter.get_positions()
            stage = "orders"
            orders = await adapter._table("orders", "ordersConfig")
            stage = "history"
            import time
            now_ms = int(time.time() * 1000)
            history = await adapter._table("ordersHistory", "ordersHistoryConfig",
                                           params={"from": now_ms - 2 * 86400000, "to": now_ms})
        except Exception as exc:
            out["failed_stage"], out["error_type"] = stage, type(exc).__name__
            print(json.dumps(out, indent=2, default=str))
            return
        upl = sum((_d(p.get("unrealizedPl")) or Decimal("0")) for p in positions)
        gross, net = _d(info.get("open_gross_pnl")), _d(info.get("open_net_pnl"))
        out["floating_pnl_check"] = {
            "positions": len(positions), "sum_unrealizedPl": str(upl),
            "diff_vs_openGrossPnL": str(upl - gross) if gross is not None else None,
            "diff_vs_openNetPnL": str(upl - net) if net is not None else None,
            "note": "requests are sequential: small diffs can be price movement; repeat to confirm"}
        out["position_columns"] = sorted({k for p in positions for k in p if k != "protection"})
        out["order_columns"] = sorted({k for o in orders for k in o})
        out["active_status_words"] = dict(Counter(str(o.get("status")) for o in orders))
        out["active_order_types"] = dict(Counter(f"{o.get('type')}/{o.get('side')}/isOpen={o.get('isOpen')}/"
                                                 f"pos={'y' if o.get('positionId') not in (None, '', '0') else 'n'}"
                                                 for o in orders))
        out["history_status_words"] = dict(Counter(str(o.get("status")) for o in history))
        snap = normalize_tradelocker(positions, orders, orders_ok=True)
        out["funded_normalization"] = {
            "complete": snap["complete"], "reason": snap["reason"],
            "positions": [{k: str(p.get(k)) for k in ("symbol", "side", "qty", "entry_price", "unrealized_pnl", "stop_loss")}
                          for p in snap["positions"]],
            "entry_orders": [{k: str(o.get(k)) for k in ("symbol", "side", "qty", "entry_price", "stop_loss")}
                             for o in snap["orders"]],
            "excluded_as_protection_or_close": len(orders) - len(snap["orders"])}
        out["contracts"] = {}
        for sym in symbols:
            try:
                try:
                    details = await adapter.get_instrument_details(sym)
                except ValueError:
                    # Same naming as deployments: the broker name is "<SYMBOL>.<suffix>" (e.g. NAS100.X).
                    names = [x["symbol"] for x in await adapter.get_symbols(query=sym)
                             if x["symbol"].split(".", 1)[0].upper() == sym.upper()]
                    if len(names) != 1:
                        raise
                    details = await adapter.get_instrument_details(names[0])
            except Exception as exc:
                out["contracts"][sym] = {"available": False, "error_type": type(exc).__name__}
                continue
            spec = await load_instrument_spec(db, sym)
            out["contracts"][sym] = {
                "broker": {k: details.get(k) for k in ("name", "lotSize", "lotStep", "minLot", "maxLot", "quotingCurrency",
                                                       "baseCurrency", "tickSize", "tickCost")},
                "master": {k: str(v) for k, v in (spec or {}).items()} or None,
                "funded_check": check_tradelocker_contract(details, spec, account_currency=info.get("currency")) or "OK"}
        await db.rollback()
    print(json.dumps(out, indent=2, default=str))


if __name__ == "__main__":
    if len(sys.argv) < 2:
        raise SystemExit("usage: tradelocker_funded_readonly_check.py <broker_account_uuid>")
    asyncio.run(main(sys.argv[1]))
