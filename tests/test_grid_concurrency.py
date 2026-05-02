"""
Concurrency tests for GridBot — the poll loop and the WebSocket fill thread
both mutate open_orders / risk / ledger state. With the RLock in place we
want to assert that a single fill is processed exactly once regardless of
which thread sees it first.
"""
import threading
import time
from unittest.mock import MagicMock, patch

import pytest

from bot.grid import GridBot, GridLevel
from bot.risk import RiskManager


def _make_bot():
    exchange = MagicMock()
    # Both callers race for the same order. After fetch returns "closed"
    # the replacement place_limit_order is invoked.
    exchange.get_open_orders.return_value = []
    exchange.fetch_order.return_value = {
        "id": "ord1", "side": "buy", "status": "closed",
        "filled": 0.001, "amount": 0.001, "average": 100.0,
        "trades": [{"id": "t1", "price": 100.0, "amount": 0.001,
                    "cost": 0.1, "fee": {"currency": "USDT", "cost": 0.0}}],
        "timestamp": 1000,
    }
    counter = {"n": 0}

    def place(side, amount, price, symbol):
        counter["n"] += 1
        return {"id": f"ord_new_{counter['n']}"}

    exchange.place_limit_order.side_effect = place

    risk = RiskManager(1000.0)
    bot = GridBot(exchange, risk)
    bot._active_spacing_pct = 1.0
    bot.open_orders["ord1"] = GridLevel(side="buy", price=100.0, amount=0.001, order_id="ord1")
    risk.reserve_capital(100.0 * 0.001)
    return bot, exchange, risk


def test_sync_and_external_fill_do_not_double_replace():
    """Polling sync_fills + WebSocket handle_external_fill racing should
    result in exactly one replacement order and consistent capital accounting."""
    bot, exchange, risk = _make_bot()

    ws_order = {
        "id": "ord1", "side": "buy", "status": "closed",
        "filled": 0.001, "amount": 0.001, "average": 100.0,
        "trades": [{"id": "t1", "price": 100.0, "amount": 0.001,
                    "cost": 0.1, "fee": {"currency": "USDT", "cost": 0.0}}],
        "timestamp": 1000,
    }

    errors = []

    def run_sync():
        try:
            with patch("config.MAX_BASE_INVENTORY", 999.0), patch("config.MIN_ORDER_USDT", 0.0):
                bot.sync_fills()
        except Exception as exc:
            errors.append(exc)

    def run_ws():
        try:
            with patch("config.MAX_BASE_INVENTORY", 999.0), patch("config.MIN_ORDER_USDT", 0.0):
                bot.handle_external_fill(ws_order)
        except Exception as exc:
            errors.append(exc)

    threads = [threading.Thread(target=run_sync), threading.Thread(target=run_ws)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=5)

    assert not errors, errors
    # Exactly one replacement order placed across both threads
    assert exchange.place_limit_order.call_count == 1
    # The filled buy released reserved capital cleanly (buy-replacement reserves
    # capital itself, so net deployed should equal only the replacement buy's
    # cost — OR 0 if the replacement side is sell, depending on spacing).
    # Since the filled level was a buy, the replacement side is a sell, so
    # capital_deployed should be 0.
    assert risk.capital_deployed == pytest.approx(0.0, abs=1e-6)
    # Inventory recorded once, not twice
    assert risk.inventory_btc == pytest.approx(0.001, abs=1e-9)


def test_handle_external_fill_uses_lock_for_unknown_order():
    """An external fill for an order we don't own must not crash or mutate open_orders."""
    bot, exchange, risk = _make_bot()
    unknown = {
        "id": "not_ours", "side": "buy", "status": "closed",
        "filled": 0.001, "average": 100.0, "trades": [],
    }
    bot.handle_external_fill(unknown)
    assert "ord1" in bot.open_orders
    assert "not_ours" not in bot.open_orders
