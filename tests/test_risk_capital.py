"""Capital-deployed accounting — record_fill is the single home for release."""
import pytest

from bot.risk import RiskManager


def test_buy_fill_releases_capital_exactly_once():
    """A reserved-then-filled buy must leave capital_deployed at zero, not negative
    or doubly clamped. Regression: callers in grid.py used to release_capital
    explicitly *before* calling record_fill, which already releases — capital
    drifted toward zero faster than reality, defeating the deployable cap."""
    risk = RiskManager(starting_equity=1000.0)
    risk.reserve_capital(100.0)
    assert risk.capital_deployed == pytest.approx(100.0)

    # cost = price * amount = 50000 * 0.002 = 100
    new = risk.record_fill("buy", price=50000.0, amount=0.002, trade_id="t1")
    assert new is True
    assert risk.capital_deployed == pytest.approx(0.0)


def test_two_reservations_one_fill_leaves_other_reservation_intact():
    """If we reserve twice (two pending buys) and only one fills, the other
    reservation must remain. release_capital clamps at zero, so a double
    release would silently zero capital_deployed — this test detects that."""
    risk = RiskManager(starting_equity=1000.0)
    risk.reserve_capital(100.0)
    risk.reserve_capital(100.0)
    assert risk.capital_deployed == pytest.approx(200.0)

    risk.record_fill("buy", price=50000.0, amount=0.002, trade_id="t1")
    assert risk.capital_deployed == pytest.approx(100.0)


def test_sell_more_than_inventory_caps_cost_basis():
    """If a sell amount exceeds tracked inventory (rounding, manual exchange
    trades, partial-fill-then-larger-counter), cost_basis must be capped at
    the actual inventory_cost. Otherwise we subtract more cost than we ever
    had, understating realized PnL."""
    risk = RiskManager(starting_equity=500.0)
    risk.reserve_capital(50.0)
    risk.record_fill("buy", price=50000.0, amount=0.001, trade_id="b1")
    assert risk.inventory_btc == pytest.approx(0.001)
    assert risk.inventory_cost == pytest.approx(50.0)

    # Sell 0.0015 BTC at 60000 (proceeds = 90). True available cost basis = 50.
    # Bug would compute cost_basis = (50/0.001)*0.0015 = 75 → realized = 90-75 = 15.
    # Fixed: cost_basis capped at 50 → realized = 90-50 = 40.
    risk.record_fill("sell", price=60000.0, amount=0.0015, trade_id="s1")
    assert risk.realized_pnl == pytest.approx(40.0)
    assert risk.inventory_btc == pytest.approx(0.0)
    assert risk.inventory_cost == pytest.approx(0.0)
