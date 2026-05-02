"""Multi-pair: per-pair MAX_BASE_INVENTORY (not the single global value)."""
import pytest
from unittest.mock import patch

from bot.risk import RiskManager


def test_per_pair_max_inventory_overrides_global():
    """Each pair gets its own ceiling; the global cfg value is just the
    fallback when the caller does not specify."""
    btc_risk = RiskManager(starting_equity=100000.0, max_base_inventory=0.01)
    eth_risk = RiskManager(starting_equity=100000.0, max_base_inventory=0.5)

    btc_risk.mark_to_market(70000.0)
    eth_risk.mark_to_market(3500.0)

    with (
        patch("config.MAX_BASE_INVENTORY", 0.01),
        patch("config.MAX_INVENTORY_FRACTION", 999.0),
    ):
        # With MAX_INVENTORY_FRACTION huge, the pair-specific hard cap binds.
        assert btc_risk.effective_max_inventory() == pytest.approx(0.01)
        assert eth_risk.effective_max_inventory() == pytest.approx(0.5)


def test_default_falls_back_to_global_when_unspecified():
    """If max_base_inventory is omitted, RiskManager uses the global config."""
    risk = RiskManager(starting_equity=100000.0)
    risk.mark_to_market(70000.0)
    with (
        patch("config.MAX_BASE_INVENTORY", 0.02),
        patch("config.MAX_INVENTORY_FRACTION", 999.0),
    ):
        assert risk.max_base_inventory == pytest.approx(0.02)
        assert risk.effective_max_inventory() == pytest.approx(0.02)
