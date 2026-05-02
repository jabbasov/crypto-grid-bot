"""Tests for ExecutionLedger from bot/ledger.py."""
import pytest

from bot.ledger import ExecutionLedger, TradeRecord


def _make_trade(order_id="ord1", trade_id="t1", side="buy", price=100.0,
                amount=0.01, fee=0.01) -> TradeRecord:
    return TradeRecord(
        order_id=order_id,
        trade_id=trade_id,
        side=side,
        price=price,
        amount=amount,
        cost=price * amount,
        fee_usdt=fee,
        timestamp_ms=1000000,
    )


class TestRecord:
    def test_record_is_idempotent(self):
        ledger = ExecutionLedger()
        trade = _make_trade(side="sell", price=110.0, amount=0.01, fee=0.01)
        assert ledger.record(trade) is True
        assert ledger.record(trade) is False
        # PnL should only count once
        pnl = ledger.realized_pnl_usdt()
        # Record again — should not change PnL
        ledger.record(trade)
        assert ledger.realized_pnl_usdt() == pnl


class TestPartialFills:
    def test_partial_fill_tracking(self):
        ledger = ExecutionLedger()
        ledger.record(_make_trade(order_id="ord1", trade_id="t1", amount=0.003))
        ledger.record(_make_trade(order_id="ord1", trade_id="t2", amount=0.004))

        assert ledger.filled_amount("ord1") == pytest.approx(0.007)
        assert ledger.is_fully_filled("ord1", 0.01) is False
        assert ledger.is_fully_filled("ord1", 0.007) is True


class TestRealizedPnl:
    def test_realized_pnl_buy_then_sell(self):
        ledger = ExecutionLedger()
        # Buy 0.01 BTC at 100
        ledger.record(_make_trade(
            order_id="buy1", trade_id="tb", side="buy",
            price=100.0, amount=0.01, fee=0.01,
        ))
        # Sell 0.01 BTC at 110
        ledger.record(_make_trade(
            order_id="sell1", trade_id="ts", side="sell",
            price=110.0, amount=0.01, fee=0.01,
        ))
        pnl = ledger.realized_pnl_usdt()
        # sells - buys = (1.10 - 0.01) - (1.00 + 0.01) = 1.09 - 1.01 = 0.08
        assert pnl > 0
        assert pnl == pytest.approx(0.08, abs=0.001)


class TestRecordFromExchange:
    def test_record_from_exchange_closed_order(self):
        ledger = ExecutionLedger()
        order = {
            "id": "exch1",
            "side": "buy",
            "status": "closed",
            "filled": 0.005,
            "average": 100.0,
            "price": 100.0,
            "trades": [],
            "timestamp": 1000000,
        }
        records = ledger.record_from_exchange(order)
        assert len(records) == 1
        assert records[0].amount == 0.005

    def test_record_from_exchange_open_order(self):
        ledger = ExecutionLedger()
        order = {
            "id": "exch2",
            "side": "buy",
            "status": "open",
            "filled": 0,
            "trades": [],
        }
        records = ledger.record_from_exchange(order)
        assert len(records) == 0

    def test_progressive_synthetic_partial_fills_not_collapsed(self):
        """Progressive partial fills with no trades list must record the
        incremental amount each time, not collapse into the first snapshot."""
        ledger = ExecutionLedger()
        snapshots = [0.001, 0.002, 0.003]
        for filled in snapshots:
            ledger.record_from_exchange({
                "id": "ord_x",
                "side": "buy",
                "status": "open" if filled < 0.003 else "closed",
                "filled": filled,
                "average": 100.0,
                "price": 100.0,
                "trades": [],
                "timestamp": 1000000,
            })
        # Cumulative amount should equal the final snapshot, not the first
        # (which would happen if synthetic IDs collided) and not the sum
        # (0.006) that would happen without incremental accounting.
        assert ledger.filled_amount("ord_x") == pytest.approx(0.003, abs=1e-9)

    def test_synthetic_idempotent_on_same_snapshot(self):
        """Repeated identical snapshots should not double-record."""
        ledger = ExecutionLedger()
        order = {
            "id": "ord_y", "side": "buy", "status": "open",
            "filled": 0.002, "average": 100.0, "trades": [],
        }
        ledger.record_from_exchange(order)
        ledger.record_from_exchange(order)
        assert ledger.filled_amount("ord_y") == pytest.approx(0.002, abs=1e-9)


class TestBnbFeeConversion:
    def _make_order(self, fee_currency: str, fee_cost: float) -> dict:
        return {
            "id": "ord_bnb",
            "side": "buy",
            "status": "closed",
            "filled": 0.01,
            "price": 50000.0,
            "timestamp": 1_000_000,
            "trades": [
                {
                    "id": "t_bnb_1",
                    "price": 50000.0,
                    "amount": 0.01,
                    "cost": 500.0,
                    "fee": {"currency": fee_currency, "cost": fee_cost},
                    "timestamp": 1_000_000,
                },
            ],
        }

    def test_bnb_fee_converted_via_lookup(self):
        ledger = ExecutionLedger()
        order = self._make_order("BNB", 0.005)
        calls: list[str] = []

        def lookup(symbol: str) -> float:
            calls.append(symbol)
            return 400.0  # BNB = 400 USDT

        records = ledger.record_from_exchange(order, price_lookup=lookup)
        assert len(records) == 1
        assert calls == ["BNB/USDT"]
        assert records[0].fee_usdt == pytest.approx(0.005 * 400.0)

    def test_bnb_fee_without_lookup_records_zero(self):
        ledger = ExecutionLedger()
        records = ledger.record_from_exchange(self._make_order("BNB", 0.005))
        assert records[0].fee_usdt == 0.0

    def test_bnb_fee_lookup_failure_records_zero(self):
        ledger = ExecutionLedger()

        def bad_lookup(symbol: str) -> float:
            raise RuntimeError("no network")

        records = ledger.record_from_exchange(
            self._make_order("BNB", 0.005), price_lookup=bad_lookup,
        )
        assert records[0].fee_usdt == 0.0

    def test_usdt_fee_not_converted(self):
        ledger = ExecutionLedger()
        calls: list[str] = []

        def lookup(symbol: str) -> float:
            calls.append(symbol)
            return 1.0

        records = ledger.record_from_exchange(
            self._make_order("USDT", 0.25), price_lookup=lookup,
        )
        assert calls == []  # USDT needs no lookup
        assert records[0].fee_usdt == pytest.approx(0.25)
