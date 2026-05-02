"""Tests for RiskManager v2 — deployable capital, inventory, drawdown, dynamic sizing."""
import json
import os
import pytest
from unittest.mock import patch

from bot.risk import RiskManager


def make_risk(equity: float = 1000.0) -> RiskManager:
    return RiskManager(starting_equity=equity)


# ---------------------------------------------------------------------------
# deployable_capital
# ---------------------------------------------------------------------------

class TestDeployableCapital:
    def test_initial_deployable(self):
        risk = make_risk(500.0)
        with patch("config.DEPLOY_RATIO", 0.80):
            assert risk.deployable_capital() == pytest.approx(400.0)

    def test_contracts_during_drawdown(self):
        risk = make_risk(1000.0)
        risk.realized_pnl = -40.0  # mtm equity = 960, dd ~ 4% of peak 1000
        with (
            patch("config.DEPLOY_RATIO", 0.80),
            patch("config.DEPLOY_RATIO_MIN", 0.50),
            patch("config.DEPLOY_RATIO_MAX", 0.90),
            patch("config.DRAWDOWN_DEPLOY_SCALE", True),
            patch("config.MAX_DRAWDOWN_PCT", 8.0),
        ):
            cap = risk.deployable_capital()
        # ratio should be between 0.50 and 0.80 — contracted from 0.80
        assert cap < 960.0 * 0.80
        assert cap > 960.0 * 0.50

    def test_no_contraction_when_scale_disabled(self):
        risk = make_risk(1000.0)
        risk.realized_pnl = -40.0  # equity = 960
        with (
            patch("config.DEPLOY_RATIO", 0.80),
            patch("config.DEPLOY_RATIO_MIN", 0.50),
            patch("config.DEPLOY_RATIO_MAX", 0.90),
            patch("config.DRAWDOWN_DEPLOY_SCALE", False),
        ):
            cap = risk.deployable_capital()
        assert cap == pytest.approx(960.0 * 0.80)

    def test_zero_equity_returns_zero(self):
        risk = make_risk(100.0)
        risk.realized_pnl = -100.0
        assert risk.deployable_capital() == 0.0

    def test_grows_with_profit(self):
        risk = make_risk(500.0)
        risk.realized_pnl = 100.0  # equity = 600
        with patch("config.DEPLOY_RATIO", 0.80):
            assert risk.deployable_capital() == pytest.approx(480.0)


# ---------------------------------------------------------------------------
# order_allowed
# ---------------------------------------------------------------------------

class TestOrderAllowed:
    def test_allows_within_cap(self):
        risk = make_risk(1000.0)
        risk.mark_to_market(50.0)
        with (
            patch("config.MAX_BASE_INVENTORY", 999.0),
            patch("config.MIN_ORDER_USDT", 1.0),
        ):
            assert risk.order_allowed(50.0, 1.0) is True

    def test_blocks_when_cap_exceeded(self):
        risk = make_risk(100.0)
        risk.mark_to_market(50.0)
        risk.capital_deployed = 75.0
        with patch("config.MIN_ORDER_USDT", 1.0):
            # deployable ~ 80 (100*0.80), 75 + 50 = 125 > 80
            assert risk.order_allowed(50.0, 1.0) is False

    def test_blocks_when_halted(self):
        risk = make_risk()
        risk.halted = True
        assert risk.order_allowed(1.0, 1.0) is False

    def test_blocks_below_min_order(self):
        risk = make_risk(1000.0)
        risk.mark_to_market(5.0)
        with patch("config.MIN_ORDER_USDT", 12.0):
            # cost = 5 * 1 = 5 < 12
            assert risk.order_allowed(5.0, 1.0) is False

    def test_blocks_buy_when_inventory_full(self):
        risk = make_risk()
        risk.mark_to_market(100.0)
        risk.inventory_btc = 0.09
        with (
            patch("config.MAX_BASE_INVENTORY", 0.1),
            patch("config.MAX_INVENTORY_FRACTION", 10.0),
            patch("config.MIN_ORDER_USDT", 1.0),
        ):
            # 0.09 + 0.02 = 0.11 > 0.1
            assert risk.order_allowed(100.0, 0.02, side="buy") is False

    def test_allows_sell_when_inventory_full(self):
        """Inventory limit only blocks buys — sells should always be allowed."""
        risk = make_risk()
        risk.mark_to_market(100.0)
        risk.inventory_btc = 0.09
        with (
            patch("config.MAX_BASE_INVENTORY", 0.1),
            patch("config.MIN_ORDER_USDT", 1.0),
        ):
            assert risk.order_allowed(100.0, 0.02, side="sell") is True


# ---------------------------------------------------------------------------
# inventory_is_heavy
# ---------------------------------------------------------------------------

class TestInventoryHeavy:
    def test_not_heavy_when_below_threshold(self):
        risk = make_risk()
        risk.mark_to_market(50000.0)
        risk.inventory_btc = 0.003
        with (
            patch("config.MAX_BASE_INVENTORY", 0.01),
            patch("config.MAX_INVENTORY_FRACTION", 10.0),
            patch("config.INVENTORY_WARN_PCT", 70.0),
        ):
            assert risk.inventory_is_heavy() is False

    def test_heavy_when_above_threshold(self):
        risk = make_risk()
        risk.mark_to_market(50000.0)
        risk.inventory_btc = 0.008  # 80% of 0.01
        with (
            patch("config.MAX_BASE_INVENTORY", 0.01),
            patch("config.MAX_INVENTORY_FRACTION", 10.0),
            patch("config.INVENTORY_WARN_PCT", 70.0),
        ):
            assert risk.inventory_is_heavy() is True

    def test_heavy_at_exactly_threshold(self):
        risk = make_risk()
        risk.mark_to_market(50000.0)
        risk.inventory_btc = 0.007  # exactly 70% of 0.01
        with (
            patch("config.MAX_BASE_INVENTORY", 0.01),
            patch("config.MAX_INVENTORY_FRACTION", 10.0),
            patch("config.INVENTORY_WARN_PCT", 70.0),
        ):
            assert risk.inventory_is_heavy() is True


# ---------------------------------------------------------------------------
# record_fill — with reserve_capital/release_capital semantics
# ---------------------------------------------------------------------------

class TestRecordFill:
    def test_buy_releases_capital_and_increases_inventory(self):
        risk = make_risk(1000.0)
        # Simulate: order placed (reserve), then filled (release)
        risk.reserve_capital(50.0)
        assert risk.capital_deployed == pytest.approx(50.0)
        risk.record_fill("buy", 100.0, 0.5)
        # Buy fill releases the reserved capital
        assert risk.capital_deployed == pytest.approx(0.0)
        assert risk.inventory_btc == pytest.approx(0.5)
        assert risk.inventory_cost == pytest.approx(50.0)

    def test_sell_does_not_touch_capital_deployed(self):
        risk = make_risk(1000.0)
        risk.reserve_capital(50.0)
        risk.record_fill("buy", 100.0, 0.5)
        # Now sell — capital_deployed should remain 0 (sells don't touch it)
        risk.record_fill("sell", 100.0, 0.5)
        assert risk.capital_deployed == pytest.approx(0.0)
        assert risk.inventory_btc == pytest.approx(0.0)

    def test_sell_books_pnl(self):
        risk = make_risk(1000.0)
        # Buy 0.1 BTC at 100 (cost = 10 USDT), then sell at 110 (proceeds = 11)
        risk.reserve_capital(10.0)
        risk.record_fill("buy", 100.0, 0.1)
        risk.record_fill("sell", 110.0, 0.1)
        assert risk.realized_pnl == pytest.approx(1.0, rel=1e-3)

    def test_drawdown_halts_bot(self):
        risk = make_risk(1000.0)
        # Need mark price set for drawdown check
        risk.mark_to_market(100.0)
        risk.reserve_capital(100.0)
        risk.record_fill("buy", 100.0, 1.0)
        with patch("config.MAX_DRAWDOWN_PCT", 5.0):
            # Sell at 40 — loss = 60, massive drawdown
            risk.mark_to_market(40.0)
            risk.record_fill("sell", 40.0, 1.0)
        assert risk.halted is True

    def test_drawdown_halt_sets_unwind(self):
        risk = make_risk(1000.0)
        risk.mark_to_market(100.0)
        risk.reserve_capital(100.0)
        risk.record_fill("buy", 100.0, 1.0)
        with patch("config.MAX_DRAWDOWN_PCT", 5.0):
            risk.mark_to_market(40.0)
            risk.record_fill("sell", 40.0, 1.0)
        assert risk.unwind_requested is True

    def test_drawdown_within_limit_does_not_halt(self):
        risk = make_risk(1000.0)
        with (
            patch("config.MAX_DRAWDOWN_PCT", 10.0),
            patch("config.ORDER_SIZE_USDT", 10.0),
        ):
            risk.record_fill("sell", 9.5, 1.0)  # tiny loss, no inventory
        assert risk.halted is False
        assert risk.unwind_requested is False

    def test_inventory_cannot_go_below_zero(self):
        risk = make_risk()
        risk.inventory_btc = 0.1
        risk.inventory_cost = 7000.0
        risk.record_fill("sell", 100.0, 0.5)  # sell more than held
        assert risk.inventory_btc >= 0.0

    def test_idempotent_with_trade_id(self):
        """Same trade_id recorded twice only changes state once."""
        risk = make_risk(1000.0)
        risk.reserve_capital(50.0)
        risk.record_fill("buy", 100.0, 0.5, trade_id="t1")
        assert risk.inventory_btc == pytest.approx(0.5)

        # Second call with same trade_id — no effect
        risk.reserve_capital(50.0)
        result = risk.record_fill("buy", 100.0, 0.5, trade_id="t1")
        assert result is False
        assert risk.inventory_btc == pytest.approx(0.5)


# ---------------------------------------------------------------------------
# mark-to-market
# ---------------------------------------------------------------------------

class TestMarkToMarket:
    def test_mtm_equity_reflects_unrealized(self):
        risk = make_risk(500.0)
        risk.reserve_capital(500.0)
        risk.record_fill("buy", 50000.0, 0.01)
        # inventory_btc=0.01, inventory_cost=500, realized_pnl=0
        # At 60000: mtm = 500 + 0 + (0.01*60000 - 500) = 500 + 100 = 600
        assert risk.mtm_equity(60000.0) == pytest.approx(600.0)
        # At 40000: mtm = 500 + 0 + (0.01*40000 - 500) = 500 - 100 = 400
        assert risk.mtm_equity(40000.0) == pytest.approx(400.0)

    def test_mark_to_market_updates_peak(self):
        risk = make_risk(500.0)
        risk.mark_to_market(50000.0)
        assert risk.peak_equity == pytest.approx(500.0)
        # Buy inventory, price goes up
        risk.reserve_capital(500.0)
        risk.record_fill("buy", 50000.0, 0.01)
        risk.mark_to_market(60000.0)
        assert risk.peak_equity == pytest.approx(600.0)

    def test_starting_inventory(self):
        risk = RiskManager(
            starting_equity=500.0,
            starting_inventory_btc=0.005,
            starting_inventory_cost=350.0,
        )
        assert risk.inventory_btc == pytest.approx(0.005)
        assert risk.inventory_cost == pytest.approx(350.0)
        # mtm at 72000: 500 + 0 + (0.005*72000 - 350) = 500 + 10 = 510
        assert risk.mtm_equity(72000.0) == pytest.approx(510.0)


# ---------------------------------------------------------------------------
# dynamic sizing
# ---------------------------------------------------------------------------

class TestDynamicSizing:
    def test_fixed_override_when_order_size_usdt_positive(self):
        risk = make_risk(1000.0)
        with (
            patch("config.ORDER_SIZE_USDT", 100.0),
            patch("config.ORDER_SIZE_MIN_USDT", 12.0),
        ):
            assert risk.current_order_size() == pytest.approx(100.0)

    def test_fixed_override_floors_to_min(self):
        risk = make_risk(1000.0)
        with (
            patch("config.ORDER_SIZE_USDT", 5.0),
            patch("config.ORDER_SIZE_MIN_USDT", 12.0),
        ):
            assert risk.current_order_size() == pytest.approx(12.0)

    def test_fraction_based_when_order_size_usdt_zero(self):
        risk = make_risk(12000.0)
        with (
            patch("config.ORDER_SIZE_USDT", 0.0),
            patch("config.ORDER_SIZE_FRACTION", 0.03),
            patch("config.ORDER_SIZE_MIN_USDT", 12.0),
            patch("config.ORDER_SIZE_MAX_USDT", 500.0),
            patch("config.DEPLOY_RATIO", 0.80),
            patch("config.DRAWDOWN_DEPLOY_SCALE", False),
        ):
            size = risk.current_order_size()
        # deployable = 12000 * 0.80 = 9600, size = 9600 * 0.03 = 288
        assert size == pytest.approx(288.0)

    def test_fraction_clamped_to_floor(self):
        risk = make_risk(500.0)
        with (
            patch("config.ORDER_SIZE_USDT", 0.0),
            patch("config.ORDER_SIZE_FRACTION", 0.03),
            patch("config.ORDER_SIZE_MIN_USDT", 12.0),
            patch("config.ORDER_SIZE_MAX_USDT", 500.0),
            patch("config.DEPLOY_RATIO", 0.80),
            patch("config.DRAWDOWN_DEPLOY_SCALE", False),
        ):
            size = risk.current_order_size()
        # deployable = 500 * 0.80 = 400, size = 400 * 0.03 = 12 (hits floor)
        assert size == pytest.approx(12.0)

    def test_fraction_clamped_to_ceiling(self):
        risk = make_risk(100000.0)
        with (
            patch("config.ORDER_SIZE_USDT", 0.0),
            patch("config.ORDER_SIZE_FRACTION", 0.03),
            patch("config.ORDER_SIZE_MIN_USDT", 12.0),
            patch("config.ORDER_SIZE_MAX_USDT", 500.0),
            patch("config.DEPLOY_RATIO", 0.80),
            patch("config.DRAWDOWN_DEPLOY_SCALE", False),
        ):
            size = risk.current_order_size()
        # deployable = 100000 * 0.80 = 80000, size = 80000 * 0.03 = 2400 → clamped to 500
        assert size == pytest.approx(500.0)

    def test_fraction_returns_min_on_zero_deployable(self):
        risk = make_risk(100.0)
        risk.realized_pnl = -100.0  # equity = 0
        with (
            patch("config.ORDER_SIZE_USDT", 0.0),
            patch("config.ORDER_SIZE_MIN_USDT", 12.0),
        ):
            assert risk.current_order_size() == pytest.approx(12.0)


# ---------------------------------------------------------------------------
# status
# ---------------------------------------------------------------------------

class TestStatus:
    def test_status_keys_present(self):
        risk = make_risk(500.0)
        risk.mark_to_market(50000.0)
        s = risk.status()
        for key in (
            "starting_equity", "equity", "mtm_equity", "mark_price",
            "peak_equity", "realized_pnl",
            "capital_deployed", "deployable_capital", "inventory_btc",
            "inventory_cost", "inventory_heavy", "drawdown_pct", "halted",
            "unwind_requested", "order_size_usdt", "order_size_mode",
            "effective_max_inventory",
        ):
            assert key in s, f"Missing key: {key}"

    def test_initial_drawdown_is_zero(self):
        risk = make_risk(500.0)
        risk.mark_to_market(50000.0)
        assert risk.status()["drawdown_pct"] == pytest.approx(0.0)

    def test_initial_inventory_is_zero(self):
        risk = make_risk(500.0)
        risk.mark_to_market(50000.0)
        assert risk.status()["inventory_btc"] == pytest.approx(0.0)

    def test_initial_unwind_not_requested(self):
        risk = make_risk(500.0)
        risk.mark_to_market(50000.0)
        assert risk.status()["unwind_requested"] is False


# ---------------------------------------------------------------------------
# save_state / load_state round-trip
# ---------------------------------------------------------------------------

class TestStatePersistence:
    def test_save_and_load_round_trip(self, tmp_path):
        risk = make_risk(500.0)
        risk.realized_pnl = 42.5
        risk.inventory_btc = 0.003
        risk.inventory_cost = 210.0
        risk.peak_equity = 550.0

        state_file = str(tmp_path / "risk_state.json")
        risk.RISK_STATE_FILE = state_file
        risk.save_state()

        risk2 = make_risk(500.0)
        risk2.RISK_STATE_FILE = state_file
        loaded = risk2.load_state()

        assert loaded is True
        assert risk2.realized_pnl == pytest.approx(42.5)
        assert risk2.inventory_btc == pytest.approx(0.003)
        assert risk2.inventory_cost == pytest.approx(210.0)
        assert risk2.peak_equity == pytest.approx(550.0)

    def test_load_returns_false_when_no_file(self, tmp_path):
        risk = make_risk(500.0)
        risk.RISK_STATE_FILE = str(tmp_path / "nonexistent.json")
        assert risk.load_state() is False

    def test_load_handles_corrupt_file(self, tmp_path):
        state_file = str(tmp_path / "risk_state.json")
        with open(state_file, "w") as f:
            f.write("not json")
        risk = make_risk(500.0)
        risk.RISK_STATE_FILE = state_file
        assert risk.load_state() is False

    def test_processed_trade_ids_persist_across_restarts(self, tmp_path):
        """Trade IDs processed before a restart must not be double-counted after."""
        state_file = str(tmp_path / "risk_state.json")
        risk = make_risk(1000.0)
        risk.RISK_STATE_FILE = state_file
        risk.reserve_capital(50.0)
        assert risk.record_fill("buy", 100.0, 0.5, trade_id="abc") is True
        risk.save_state()

        risk2 = make_risk(1000.0)
        risk2.RISK_STATE_FILE = state_file
        assert risk2.load_state() is True
        # Same trade_id — must be rejected as duplicate after restart
        assert risk2.record_fill("buy", 100.0, 0.5, trade_id="abc") is False

    def test_processed_trade_ids_bounded_retention(self):
        """The set of processed trade IDs should stay under the cap."""
        from bot.risk import _PROCESSED_TRADE_ID_LIMIT
        risk = make_risk(1_000_000.0)
        risk.reserve_capital(100.0)
        # Record enough fills that the oldest entries get trimmed
        for i in range(_PROCESSED_TRADE_ID_LIMIT + 50):
            risk.record_fill("buy", 1.0, 0.0001, trade_id=f"t{i}")
        assert len(risk._processed_trade_ids) == _PROCESSED_TRADE_ID_LIMIT
        # Oldest IDs should have been evicted
        assert "t0" not in risk._processed_trade_ids
        # Most recent IDs should still be present
        assert f"t{_PROCESSED_TRADE_ID_LIMIT + 49}" in risk._processed_trade_ids


# ---------------------------------------------------------------------------
# effective_max_inventory
# ---------------------------------------------------------------------------

class TestEffectiveMaxInventory:
    def test_raises_without_mark_price(self):
        """Without a mark price the fraction cap collapses to the hard ceiling,
        which is unsafe on small accounts at high prices — refuse rather than
        silently allow an oversized buy."""
        risk = make_risk(500.0)
        with pytest.raises(RuntimeError):
            risk.effective_max_inventory()

    def test_returns_fraction_cap_when_smaller(self):
        """On a $500 account at BTC=$70k, fraction cap < MAX_BASE_INVENTORY."""
        risk = make_risk(500.0)
        risk.mark_to_market(70000.0)
        with (
            patch("config.MAX_BASE_INVENTORY", 0.01),
            patch("config.MAX_INVENTORY_FRACTION", 0.30),
        ):
            cap = risk.effective_max_inventory()
            # fraction cap = 500 * 0.30 / 70000 = 0.00214
            expected = 500.0 * 0.30 / 70000.0
            assert cap == pytest.approx(expected, rel=1e-4)
            assert cap < 0.01

    def test_returns_max_base_when_fraction_larger(self):
        """On a large account, MAX_BASE_INVENTORY is the binding constraint."""
        risk = make_risk(100000.0)
        risk.mark_to_market(70000.0)
        with (
            patch("config.MAX_BASE_INVENTORY", 0.01),
            patch("config.MAX_INVENTORY_FRACTION", 0.30),
        ):
            cap = risk.effective_max_inventory()
            # fraction cap = 100000 * 0.30 / 70000 = 0.4286 >> 0.01
            assert cap == pytest.approx(0.01)

    def test_order_allowed_uses_effective_cap(self):
        """order_allowed should reject buys that exceed the effective cap."""
        risk = make_risk(500.0)
        risk.mark_to_market(70000.0)
        with (
            patch("config.MAX_BASE_INVENTORY", 0.01),
            patch("config.MAX_INVENTORY_FRACTION", 0.30),
            patch("config.MIN_ORDER_USDT", 1.0),
        ):
            effective = risk.effective_max_inventory()
            # Try to buy more than effective cap
            assert risk.order_allowed(70000.0, effective + 0.001, side="buy") is False
