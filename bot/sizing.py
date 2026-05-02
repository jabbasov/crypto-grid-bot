"""
Position sizing and grid spacing — fee-aware, equity-scaled, no Kelly.

Design principles:
  - Grid spacing must always exceed round-trip costs by a configurable multiple.
    Spacing below this floor means negative expected edge → grid must not deploy.
  - Order size scales linearly with equity (simple, predictable, no Kelly).
  - As equity grows, optionally expand grid levels while keeping per-level size viable.
"""
import logging

import config as cfg

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Fee-aware spacing
# ---------------------------------------------------------------------------

def enforce_min_spacing(spacing_pct: float) -> float:
    """
    Clamp spacing to the minimum viable level.
    Returns the spacing unchanged if above floor, or the floor if below.
    Logs a warning if the floor was applied.
    """
    floor = cfg.min_viable_spacing_pct()
    if spacing_pct < floor:
        logger.warning(
            "Spacing %.3f%% below fee floor %.3f%% (RT cost=%.3f%% x %.1fx) — clamped",
            spacing_pct, floor, cfg.round_trip_cost_pct(), cfg.MIN_SPACING_COST_MULTIPLE,
        )
        return floor
    return spacing_pct


def spacing_is_viable(spacing_pct: float) -> bool:
    """Check whether a given spacing can produce positive expected edge."""
    return spacing_pct >= cfg.min_viable_spacing_pct()


def net_edge_per_round_trip(spacing_pct: float) -> float:
    """Expected PnL per grid round-trip as a % of notional, after all costs."""
    return spacing_pct - cfg.round_trip_cost_pct()


# ---------------------------------------------------------------------------
# Volatility-adjusted spacing (preserved from v1, with fee floor)
# ---------------------------------------------------------------------------

def volatility_adjusted_spacing(
    base_spacing_pct: float,
    realized_vol: float,
    base_vol: float = 0.80,
    min_pct: float = 0.3,
    max_pct: float = 5.0,
) -> float:
    """
    Scale grid spacing with realized volatility, then enforce fee floor.
    At base_vol the output equals base_spacing_pct; above/below it scales linearly.
    """
    if base_vol <= 0 or realized_vol <= 0:
        return enforce_min_spacing(base_spacing_pct)
    raw = base_spacing_pct * (realized_vol / base_vol)
    clamped = max(min_pct, min(max_pct, raw))
    return enforce_min_spacing(clamped)


# ---------------------------------------------------------------------------
# Order sizing — simple equity scaling
# ---------------------------------------------------------------------------

def equity_scaled_order_size(
    current_equity: float,
    starting_equity: float,
    base_order_size: float,
    min_fraction: float = 0.5,
    max_fraction: float = 1.5,
) -> float:
    """
    Scale order size proportionally to equity, clamped to [min, max] fraction of base.
    Never returns below MIN_ORDER_USDT.
    """
    if starting_equity <= 0:
        return max(base_order_size, cfg.MIN_ORDER_USDT)
    scale = max(min_fraction, min(max_fraction, current_equity / starting_equity))
    size = round(base_order_size * scale, 2)
    if size < cfg.MIN_ORDER_USDT:
        logger.warning("Order size %.2f below MIN_ORDER_USDT (%.2f) — floored", size, cfg.MIN_ORDER_USDT)
        return cfg.MIN_ORDER_USDT
    return size


# ---------------------------------------------------------------------------
# Dynamic grid level count (optional, for scaling with equity)
# ---------------------------------------------------------------------------

def equity_scaled_levels(
    base_levels: int,
    current_equity: float,
    starting_equity: float,
    max_levels: int = 15,
) -> int:
    """
    Optionally expand grid levels as equity grows.
    Increases by 1 level per 50% equity growth, up to max_levels.
    Never goes below base_levels.
    """
    if starting_equity <= 0:
        return base_levels
    growth = current_equity / starting_equity
    extra = int((growth - 1.0) / 0.50)  # +1 level per 50% growth
    extra = max(0, extra)
    return min(base_levels + extra, max_levels)
