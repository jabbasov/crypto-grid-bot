"""
Tests for InventoryUnwinder — ensures idempotent fill accounting when the
exchange returns the same partial fill snapshot across successive polls.
"""
import time
from unittest.mock import MagicMock, patch

import pytest

from bot.ledger import ExecutionLedger
from bot.risk import RiskManager
from bot.unwind import InventoryUnwinder


def _make_unwinder(balance=0.002, bid=100.0, ask=100.1):
    exchange = MagicMock()
    exchange.get_balance.return_value = balance
    exchange.get_bid_ask.return_value = (bid, ask)
    exchange.place_limit_order.return_value = {"id": "unwind1"}
    risk = RiskManager(500.0, starting_inventory_btc=balance, starting_inventory_cost=150.0)
    risk.mark_to_market(bid)
    notifier = MagicMock()
    ledger = ExecutionLedger()
    unwinder = InventoryUnwinder(exchange, risk, notifier, ledger=ledger)
    return unwinder, exchange, risk, ledger


def test_repeated_partial_snapshot_not_double_booked():
    """If two poll iterations see the same partial-fill snapshot, realized
    PnL must be recorded exactly once."""
    unwinder, exchange, risk, ledger = _make_unwinder(balance=0.002)

    # Exchange returns the same 'partial' snapshot twice, then 'closed'.
    partial = {
        "id": "unwind1", "side": "sell", "status": "open",
        "filled": 0.001, "amount": 0.002, "average": 100.0, "trades": [],
        "timestamp": 1,
    }
    closed = {
        "id": "unwind1", "side": "sell", "status": "closed",
        "filled": 0.002, "amount": 0.002, "average": 100.0, "trades": [],
        "timestamp": 2,
    }
    exchange.fetch_order.side_effect = [partial, partial, closed]

    with (
        patch("time.sleep", lambda _: None),
        patch("config.UNWIND_MAX_SLIPPAGE_PCT", 0.5),
        patch("config.UNWIND_TIMEOUT_SECONDS", 3600),
    ):
        ok = unwinder.unwind("BTC/USDT")

    assert ok is True
    # Ledger should have recorded exactly two incremental synthetic trades
    # (the 0.001 partial and the 0.001 tail that filled the order).
    total = sum(t.amount for t in ledger.all_trades())
    assert total == pytest.approx(0.002, abs=1e-9)
    # Risk inventory should now be zero — 0.002 starting - 0.002 sold.
    assert risk.inventory_btc == pytest.approx(0.0, abs=1e-9)


def test_unwind_aborts_on_wide_spread():
    unwinder, exchange, risk, _ = _make_unwinder(bid=100.0, ask=102.0)
    with patch("config.UNWIND_MAX_SLIPPAGE_PCT", 0.5):
        ok = unwinder.unwind("BTC/USDT")
    assert ok is False
    exchange.place_limit_order.assert_not_called()
