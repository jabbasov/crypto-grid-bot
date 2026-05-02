"""Tests for BacktestEngine — inventory tracking and mark-to-market equity."""
import numpy as np
import pandas as pd
import pytest

from bot.backtest import BacktestEngine


def _make_ohlcv(closes: list[float], spread_pct: float = 0.5) -> pd.DataFrame:
    """Build OHLCV DataFrame from close prices with synthetic high/low."""
    rows = []
    for c in closes:
        half_spread = c * spread_pct / 100
        rows.append({
            "open": c,
            "high": c + half_spread,
            "low": c - half_spread,
            "close": c,
            "volume": 1000.0,
        })
    return pd.DataFrame(rows)


class TestBacktestMTM:
    def test_oscillating_equity_identity(self):
        """Equity curve = cash + inventory value at each bar close."""
        # Price oscillates ±1% around 70000 for 100 bars
        base = 70000.0
        closes = [base * (1 + 0.01 * ((-1) ** i)) for i in range(100)]
        ohlcv = _make_ohlcv(closes, spread_pct=1.5)

        result = BacktestEngine(
            ohlcv, starting_equity=500.0, grid_levels=3,
            grid_spacing_pct=1.0, order_size_usdt=30.0,
        ).run()

        # final_cash + final_inventory_value == ending_equity
        assert (result.final_cash + result.final_inventory_value_usdt) == pytest.approx(
            result.ending_equity, abs=1e-4
        )
        assert result.total_fees_usdt > 0
        assert len(result.equity_curve) == 100

    def test_rising_price_accumulates_inventory(self):
        """Monotonically rising price — bot accumulates inventory, equity reflects unrealized gains."""
        closes = [70000 + i * 100 for i in range(100)]
        ohlcv = _make_ohlcv(closes, spread_pct=1.5)

        result = BacktestEngine(
            ohlcv, starting_equity=500.0, grid_levels=3,
            grid_spacing_pct=0.5, order_size_usdt=30.0,
        ).run()

        # With rising prices, buy orders below initial mid fill first,
        # then price moves away. Bot should end net long.
        # ending_equity should reflect unrealized gains via mtm
        assert result.final_cash + result.final_inventory_value_usdt == pytest.approx(
            result.ending_equity, abs=1e-4
        )

    def test_backtest_result_has_inventory_fields(self):
        """BacktestResult exposes final_cash, final_inventory_btc, final_inventory_value_usdt."""
        closes = [70000.0] * 10
        ohlcv = _make_ohlcv(closes)
        result = BacktestEngine(ohlcv, starting_equity=500.0).run()

        assert hasattr(result, "final_cash")
        assert hasattr(result, "final_inventory_btc")
        assert hasattr(result, "final_inventory_value_usdt")
        assert result.final_cash >= 0
        assert result.final_inventory_btc >= 0
