"""Cold-start cost basis: marking pre-existing inventory at current price
keeps mtm_equity / peak_equity honest at startup (a zero cost basis would
inflate peak_equity by the entire mark value, mis-calibrating drawdown halts)."""
import pytest

from bot.risk import RiskManager


def test_cold_start_marks_inventory_at_current_price():
    """When starting_inventory_cost = pair_base * pair_price, the first
    mark_to_market produces zero unrealized PnL and a sensible peak_equity."""
    risk = RiskManager(
        starting_equity=500.0,
        starting_inventory_btc=0.01,
        starting_inventory_cost=0.01 * 60000.0,
    )
    equity = risk.mark_to_market(60000.0)
    assert risk.mtm_equity() == pytest.approx(500.0)
    assert risk.peak_equity == pytest.approx(500.0)
    assert equity == pytest.approx(500.0)


def test_buggy_zero_cost_basis_inflates_peak():
    """Demonstrates the prior bug: with cost basis 0, the entire mark value
    is reported as unrealized profit — peak_equity includes it, and a
    perfectly normal drop from 60k → 55k registers as drawdown."""
    risk = RiskManager(
        starting_equity=500.0,
        starting_inventory_btc=0.01,
        starting_inventory_cost=0.0,
    )
    risk.mark_to_market(60000.0)
    # Inflated mtm: 500 + 0 + (0.01 * 60000 - 0) = 1100
    assert risk.mtm_equity() == pytest.approx(1100.0)
    assert risk.peak_equity == pytest.approx(1100.0)

    # Normal price drop now reads as drawdown vs. the artificial peak
    new_equity = risk.mark_to_market(55000.0)
    # mtm now = 500 + (0.01 * 55000) = 1050; drawdown = (1100-1050)/1100 ~ 4.5%
    assert new_equity == pytest.approx(1050.0)
    assert risk.peak_equity == pytest.approx(1100.0)
    drawdown_pct = (risk.peak_equity - new_equity) / risk.peak_equity * 100
    assert drawdown_pct > 4.0
