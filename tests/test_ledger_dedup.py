"""Ledger deduplication across the trades-list and synthetic paths.

Regression: when an order delivered a fill via the trades-list path first
(e.g. WebSocket executionReport with full trade detail), then later a polling
fetch_order returned trades=[] with cumulative `filled`, the synthetic path
computed `increment = filled - 0` and re-recorded the entire amount under a
fresh synthetic ID — bypassing dedup and double-counting in risk."""
import pytest

from bot.ledger import ExecutionLedger


def test_trades_list_then_synthetic_does_not_double_count():
    """A trades-list fill followed by a synthetic snapshot of the same total
    yields no new records and the ledger filled_amount stays at the truth."""
    ledger = ExecutionLedger()

    # First call: trades-list path delivers a single trade of 0.001
    order_v1 = {
        "id": "ord1",
        "side": "buy",
        "filled": 0.001,
        "average": 50000.0,
        "trades": [
            {"id": "trade-A", "price": 50000.0, "amount": 0.001, "cost": 50.0,
             "timestamp": 1, "fee": {"cost": 0.0, "currency": "USDT"}},
        ],
    }
    new1 = ledger.record_from_exchange(order_v1)
    assert len(new1) == 1
    assert ledger.filled_amount("ord1") == pytest.approx(0.001)

    # Second call: same order, no trades list, cumulative filled unchanged
    order_v2 = {
        "id": "ord1",
        "side": "buy",
        "filled": 0.001,
        "average": 50000.0,
        "trades": [],
    }
    new2 = ledger.record_from_exchange(order_v2)
    assert new2 == []
    assert ledger.filled_amount("ord1") == pytest.approx(0.001)


def test_progressive_partial_fills_via_synthetic_path():
    """Legitimate use case: cumulative filled grows over polling cycles
    without trade IDs. Each call records only the delta."""
    ledger = ExecutionLedger()

    snapshot1 = {
        "id": "ord2", "side": "buy", "filled": 0.0, "average": 50000.0,
        "trades": [],
    }
    new = ledger.record_from_exchange(snapshot1)
    assert new == []  # nothing filled yet

    snapshot2 = {
        "id": "ord2", "side": "buy", "filled": 0.001, "average": 50000.0,
        "trades": [],
    }
    new = ledger.record_from_exchange(snapshot2)
    assert len(new) == 1
    assert new[0].amount == pytest.approx(0.001)

    snapshot3 = {
        "id": "ord2", "side": "buy", "filled": 0.002, "average": 50000.0,
        "trades": [],
    }
    new = ledger.record_from_exchange(snapshot3)
    assert len(new) == 1
    assert new[0].amount == pytest.approx(0.001)

    assert ledger.filled_amount("ord2") == pytest.approx(0.002)
