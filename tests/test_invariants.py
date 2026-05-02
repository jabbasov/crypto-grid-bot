"""
Invariant property tests for RiskManager.

After every state change, these must hold:
  realized_pnl + (inventory_btc * mark_price) - inventory_cost
    == net_cash_flow (sum of sell proceeds - buy costs across all fills)

  capital_deployed >= 0
  inventory_btc >= 0
"""
import random

import pytest
from unittest.mock import patch

from bot.risk import RiskManager


class TestAccountingInvariant:
    """Randomized fill sequence verifying the accounting identity."""

    def test_random_fill_sequence(self):
        random.seed(42)
        risk = RiskManager(starting_equity=500.0)

        net_cash_flow = 0.0  # tracks (sell proceeds) - (buy costs) across all fills
        mark_price = 70000.0

        for _ in range(100):
            price = random.uniform(60000, 80000)
            amount = random.uniform(0.0001, 0.001)

            # Decide side: sell only if we have enough inventory
            if risk.inventory_btc >= amount and random.random() < 0.5:
                side = "sell"
            else:
                side = "buy"

            cost = price * amount

            if side == "buy":
                risk.reserve_capital(cost)
                risk.record_fill("buy", price, amount)
                net_cash_flow -= cost
            else:
                risk.record_fill("sell", price, amount)
                net_cash_flow += cost

            # Update mark price
            mark_price = price
            risk.mark_to_market(mark_price)

            # INVARIANT: realized_pnl - inventory_cost == net_cash_flow
            # (because mtm_equity = starting + realized + inv*price - inv_cost
            #  and also   mtm_equity = starting + net_cash_flow + inv*price)
            lhs = risk.realized_pnl - risk.inventory_cost
            assert lhs == pytest.approx(net_cash_flow, abs=1e-6), (
                f"Accounting mismatch: realized={risk.realized_pnl:.6f} "
                f"inv_cost={risk.inventory_cost:.6f} lhs={lhs:.6f} "
                f"vs net_cash_flow={net_cash_flow:.6f}"
            )

            assert risk.capital_deployed >= 0, "capital_deployed went negative"
            assert risk.inventory_btc >= 0, "inventory_btc went negative"

    def test_preexisting_inventory_then_sell(self):
        """Start with pre-existing BTC inventory and sell it."""
        risk = RiskManager(
            starting_equity=500.0,
            starting_inventory_btc=0.005,
            starting_inventory_cost=350.0,
        )
        assert risk.inventory_btc == pytest.approx(0.005)
        assert risk.inventory_cost == pytest.approx(350.0)

        # Sell all inventory at a profit
        sell_price = 72000.0
        sell_amount = 0.005
        risk.record_fill("sell", sell_price, sell_amount)

        # proceeds = 72000 * 0.005 = 360
        # cost_basis = (350 / 0.005) * 0.005 = 350
        # realized_pnl = 360 - 350 = 10
        assert risk.realized_pnl == pytest.approx(10.0, abs=1e-6)
        assert risk.inventory_btc == pytest.approx(0.0, abs=1e-9)
        assert risk.inventory_cost == pytest.approx(0.0, abs=1e-6)

    def test_mtm_equity_tracks_unrealized(self):
        """mark_to_market equity reflects unrealized PnL on inventory."""
        risk = RiskManager(starting_equity=500.0)
        # Buy 0.01 BTC at 50000 (cost = 500)
        risk.reserve_capital(500.0)
        risk.record_fill("buy", 50000.0, 0.01)

        # Mark at 60000 — unrealized gain = 0.01 * 60000 - 500 = 100
        mtm = risk.mark_to_market(60000.0)
        expected = 500.0 + 0.0 + (0.01 * 60000 - 500.0)  # starting + realized + unrealized
        assert mtm == pytest.approx(expected, abs=1e-6)

        # Mark at 40000 — unrealized loss = 0.01 * 40000 - 500 = -100
        mtm = risk.mark_to_market(40000.0)
        expected = 500.0 + 0.0 + (0.01 * 40000 - 500.0)
        assert mtm == pytest.approx(expected, abs=1e-6)
