"""Tests for GridBot v2 — fee-aware grid, re-centering, no stop-losses."""
import time
import pytest
from unittest.mock import MagicMock, patch, call

from bot.grid import GridBot, GridLevel
from bot.risk import RiskManager


def make_bot(starting_equity: float = 500.0):
    exchange = MagicMock()
    exchange.get_open_orders.return_value = []
    exchange.fetch_ohlcv.return_value = [50000.0] * 50
    # Default pass-through rounding — tests that care configure explicit side_effects.
    exchange.round_price.side_effect = lambda sym, p: round(float(p), 2)
    exchange.round_amount.side_effect = lambda sym, a: round(float(a), 6)
    exchange.min_notional.return_value = 0.0
    risk = RiskManager(starting_equity)
    bot = GridBot(exchange, risk)
    return bot, exchange, risk


# ---------------------------------------------------------------------------
# build_grid
# ---------------------------------------------------------------------------

class TestBuildGrid:
    def test_level_count(self):
        bot, _, _ = make_bot()
        with patch("config.GRID_LEVELS", 5):
            levels = bot.build_grid(100.0)
        assert len(levels) == 10  # 5 buys + 5 sells

    def test_buys_below_mid(self):
        bot, _, _ = make_bot()
        levels = bot.build_grid(100.0)
        assert all(l.price < 100.0 for l in levels if l.side == "buy")

    def test_sells_above_mid(self):
        bot, _, _ = make_bot()
        levels = bot.build_grid(100.0)
        assert all(l.price > 100.0 for l in levels if l.side == "sell")

    def test_levels_sorted_ascending(self):
        bot, _, _ = make_bot()
        prices = [l.price for l in bot.build_grid(100.0)]
        assert prices == sorted(prices)

    def test_stores_grid_mid_price(self):
        bot, _, _ = make_bot()
        bot.build_grid(12345.0)
        assert bot._grid_mid_price == 12345.0

    def test_spacing_enforced_above_fee_floor(self):
        """Vol-adjusted spacing below fee floor gets clamped up."""
        bot, _, _ = make_bot()
        with (
            patch("config.GRID_LEVELS", 1),
            patch("config.GRID_SPACING_PCT", 0.05),  # way below fee floor
            patch("config.MIN_SPACING_COST_MULTIPLE", 3.0),
            patch("config.TAKER_FEE_PCT", 0.10),
            patch("config.SLIPPAGE_BPS", 5.0),
        ):
            levels = bot.build_grid(100.0)
        buy = next(l for l in levels if l.side == "buy")
        # spacing should be at least 0.90% (RT cost 0.30% × 3), so buy <= 99.10
        assert buy.price <= 99.10

    def test_build_grid_applies_exchange_rounding(self):
        """Levels are rounded via exchange.round_price / round_amount."""
        bot, exchange, _ = make_bot()
        # Round to whole-dollar price, and to 4 decimal BTC amount.
        exchange.round_price.side_effect = lambda sym, p: round(p, 0)
        exchange.round_amount.side_effect = lambda sym, a: round(a, 4)
        exchange.min_notional.return_value = 0.0
        with patch("config.GRID_LEVELS", 2), patch("config.GRID_SPACING_PCT", 1.0):
            levels = bot.build_grid(50000.123)
        for lv in levels:
            assert lv.price == round(lv.price, 0)
            assert lv.amount == round(lv.amount, 4)

    def test_build_grid_rejects_sub_min_notional(self):
        """Levels whose price * amount < min_notional are dropped."""
        bot, exchange, _ = make_bot()
        exchange.round_price.side_effect = lambda sym, p: round(p, 2)
        exchange.round_amount.side_effect = lambda sym, a: round(a, 6)
        # At ORDER_SIZE_USDT=50 the notional is ~50 per level — set min above that.
        exchange.min_notional.return_value = 1_000_000.0
        with patch("config.GRID_LEVELS", 3), patch("config.GRID_SPACING_PCT", 1.0):
            levels = bot.build_grid(50000.0)
        assert levels == []


# ---------------------------------------------------------------------------
# place_grid — dynamic capital cap + inventory bias + reserve_capital
# ---------------------------------------------------------------------------

class TestPlaceGrid:
    def test_respects_deployable_capital(self):
        bot, exchange, risk = make_bot(500.0)
        exchange.place_limit_order.return_value = {"id": "1"}
        with patch("config.GRID_LEVELS", 5), patch("config.GRID_SPACING_PCT", 1.0):
            bot.build_grid(100.0)
            bot.place_grid()
        # With 500 * 0.80 = 400 deployable and ~50 per level, should place some but not unlimited
        assert exchange.place_limit_order.call_count > 0

    def test_inventory_heavy_skips_buys(self):
        bot, exchange, risk = make_bot(500.0)
        risk.inventory_btc = 0.009  # 90% of 0.01 MAX_BASE_INVENTORY
        risk.mark_to_market(100.0)
        exchange.place_limit_order.return_value = {"id": "1"}
        with (
            patch("config.GRID_LEVELS", 2),
            patch("config.GRID_SPACING_PCT", 1.0),
            patch("config.INVENTORY_WARN_PCT", 70.0),
            patch("config.MAX_BASE_INVENTORY", 0.01),
            patch("config.MAX_INVENTORY_FRACTION", 999.0),
        ):
            bot.build_grid(100.0)
            bot.place_grid()
        # Only sell-side orders should be placed
        for c in exchange.place_limit_order.call_args_list:
            assert c.args[0] == "sell"

    def test_place_grid_reserves_capital_for_buys(self):
        """place_grid must call reserve_capital for each buy order placed."""
        bot, exchange, risk = make_bot(10000.0)
        risk.mark_to_market(100.0)
        order_counter = [0]

        def fake_place(side, amount, price, symbol):
            order_counter[0] += 1
            return {"id": f"ord{order_counter[0]}"}

        exchange.place_limit_order.side_effect = fake_place

        with (
            patch("config.GRID_LEVELS", 2),
            patch("config.GRID_SPACING_PCT", 1.0),
            patch("config.MIN_ORDER_USDT", 0.01),
            patch("config.MAX_BASE_INVENTORY", 999.0),
            patch("config.MAX_INVENTORY_FRACTION", 999.0),
        ):
            bot.build_grid(100.0)
            bot.place_grid()

        # capital_deployed should equal sum of buy order costs
        buy_cost = sum(
            level.price * level.amount
            for level in bot.open_orders.values()
            if level.side == "buy"
        )
        assert risk.capital_deployed == pytest.approx(buy_cost, rel=1e-4)


# ---------------------------------------------------------------------------
# Re-centering
# ---------------------------------------------------------------------------

class TestRecenter:
    def test_needs_recenter_requires_two_confirmations(self):
        bot, _, _ = make_bot()
        bot._grid_mid_price = 100.0
        bot._last_recenter_time = 0  # cooldown elapsed long ago
        with patch("config.RECENTER_DRIFT_PCT", 3.0), patch("config.RECENTER_COOLDOWN", 0):
            # First call: drift exceeds threshold, but needs confirmation
            assert bot.needs_recenter(104.0) is False
            # Second call: confirmed — should return True
            assert bot.needs_recenter(104.0) is True

    def test_drift_counter_resets_when_no_drift(self):
        bot, _, _ = make_bot()
        bot._grid_mid_price = 100.0
        bot._last_recenter_time = 0
        with patch("config.RECENTER_DRIFT_PCT", 3.0), patch("config.RECENTER_COOLDOWN", 0):
            # First call with drift
            assert bot.needs_recenter(104.0) is False
            # Price comes back — counter resets
            assert bot.needs_recenter(101.0) is False
            # Drift again — needs fresh confirmation
            assert bot.needs_recenter(104.0) is False
            assert bot.needs_recenter(104.0) is True

    def test_no_drift_returns_false(self):
        bot, _, _ = make_bot()
        bot._grid_mid_price = 100.0
        bot._last_recenter_time = 0
        with patch("config.RECENTER_DRIFT_PCT", 3.0):
            assert bot.needs_recenter(101.0) is False

    def test_needs_recenter_respects_cooldown(self):
        bot, _, _ = make_bot()
        bot._grid_mid_price = 100.0
        bot._last_recenter_time = time.time()  # just re-centered
        with patch("config.RECENTER_DRIFT_PCT", 3.0), patch("config.RECENTER_COOLDOWN", 300):
            # Cooldown not elapsed — resets counter and returns False
            assert bot.needs_recenter(104.0) is False

    def test_recenter_cancels_and_rebuilds(self):
        bot, exchange, _ = make_bot()
        exchange.place_limit_order.return_value = {"id": "1"}
        bot._grid_mid_price = 100.0
        bot.open_orders["old1"] = GridLevel("buy", 99.0, 0.001, "old1")

        with patch("config.GRID_LEVELS", 1), patch("config.GRID_SPACING_PCT", 1.0):
            bot.recenter(110.0)

        exchange.cancel_order.assert_called()
        assert bot._grid_mid_price == 110.0
        assert len(bot.open_orders) > 0

    def test_recenter_calls_sync_fills_before_cancel(self):
        """recenter must call sync_fills before cancel_all."""
        bot, exchange, _ = make_bot()
        exchange.place_limit_order.return_value = {"id": "1"}
        bot._grid_mid_price = 100.0

        call_order = []
        original_sync = bot.sync_fills
        original_cancel = bot.cancel_all

        def mock_sync():
            call_order.append("sync_fills")
            # Don't call original to avoid side effects
        def mock_cancel():
            call_order.append("cancel_all")

        bot.sync_fills = mock_sync
        bot.cancel_all = mock_cancel

        with patch("config.GRID_LEVELS", 1), patch("config.GRID_SPACING_PCT", 1.0):
            bot.recenter(110.0)

        assert call_order.index("sync_fills") < call_order.index("cancel_all")


# ---------------------------------------------------------------------------
# sync_fills — execution-based, no stop-loss
# ---------------------------------------------------------------------------

class TestSyncFills:
    def _make_with_order(self, side: str, price: float = 100.0):
        bot, exchange, risk = make_bot()
        level = GridLevel(side=side, price=price, amount=0.001, order_id="ord1")
        bot.open_orders["ord1"] = level
        exchange.get_open_orders.return_value = []
        return bot, exchange, risk

    def test_confirmed_fill_triggers_replacement(self):
        bot, exchange, _ = self._make_with_order("buy", 100.0)
        exchange.fetch_order.return_value = {
            "id": "ord1", "side": "buy", "status": "closed",
            "filled": 0.001, "amount": 0.001, "average": 100.0, "trades": [],
        }
        exchange.place_limit_order.return_value = {"id": "ord2"}
        with patch("config.MAX_BASE_INVENTORY", 999.0), patch("config.MIN_ORDER_USDT", 0.0):
            bot.sync_fills()
        exchange.place_limit_order.assert_called_once()
        assert exchange.place_limit_order.call_args.args[0] == "sell"

    def test_external_cancel_no_replacement(self):
        bot, exchange, _ = self._make_with_order("buy", 100.0)
        exchange.fetch_order.return_value = {
            "id": "ord1", "status": "canceled", "filled": 0.0, "amount": 0.001,
        }
        bot.sync_fills()
        exchange.place_limit_order.assert_not_called()
        assert "ord1" not in bot.open_orders

    def test_external_cancel_releases_capital_for_buys(self):
        bot, exchange, risk = self._make_with_order("buy", 100.0)
        risk.reserve_capital(100.0 * 0.001)  # simulate prior reservation
        exchange.fetch_order.return_value = {
            "id": "ord1", "status": "canceled", "filled": 0.0, "amount": 0.001,
        }
        bot.sync_fills()
        assert risk.capital_deployed == pytest.approx(0.0)

    def test_transient_disappearance_no_action(self):
        bot, exchange, _ = self._make_with_order("buy", 100.0)
        exchange.fetch_order.return_value = {
            "id": "ord1", "status": "open", "filled": 0.0, "amount": 0.001,
        }
        bot.sync_fills()
        assert "ord1" in bot.open_orders


# ---------------------------------------------------------------------------
# cancel_all — handles fill-during-cancel race
# ---------------------------------------------------------------------------

class TestCancelAll:
    def test_cancels_all(self):
        bot, exchange, _ = make_bot()
        bot.open_orders = {
            "a": GridLevel("buy", 99.0, 0.001, "a"),
            "b": GridLevel("sell", 101.0, 0.001, "b"),
        }
        bot.cancel_all()
        assert exchange.cancel_order.call_count == 2
        assert bot.open_orders == {}

    def test_cancel_all_records_fill_on_race(self):
        """If cancel_order raises and fetch_order shows closed, record the fill."""
        bot, exchange, risk = make_bot()
        bot.open_orders = {
            "a": GridLevel("buy", 99.0, 0.001, "a"),
        }
        risk.reserve_capital(99.0 * 0.001)

        exchange.cancel_order.side_effect = Exception("OrderNotFound")
        exchange.fetch_order.return_value = {
            "id": "a", "side": "buy", "status": "closed",
            "filled": 0.001, "amount": 0.001, "average": 99.0, "trades": [],
        }
        bot.cancel_all()

        assert "a" not in bot.open_orders
        assert risk.inventory_btc == pytest.approx(0.001)
        assert risk.capital_deployed == pytest.approx(0.0)

    def test_cancel_all_releases_capital_for_buys(self):
        bot, exchange, risk = make_bot()
        bot.open_orders = {
            "a": GridLevel("buy", 99.0, 0.001, "a"),
        }
        risk.reserve_capital(99.0 * 0.001)
        assert risk.capital_deployed > 0

        bot.cancel_all()
        assert risk.capital_deployed == pytest.approx(0.0)


# ---------------------------------------------------------------------------
# _persist saves risk state
# ---------------------------------------------------------------------------

class TestPersist:
    def test_persist_calls_risk_save_state(self):
        bot, exchange, risk = make_bot()
        risk.save_state = MagicMock()
        bot._persist()
        risk.save_state.assert_called_once()
