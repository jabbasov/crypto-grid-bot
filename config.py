# ============================================================
# Crypto Grid Bot v2 — configuration
# All monetary values in USDT unless noted.
# Call validate() at startup to catch inconsistent settings.
# ============================================================

SYMBOL = "BTC/USDT"

# ------------------------------------------------------------
# Multi-pair support
# When SYMBOLS has more than one entry, the bot runs a grid per pair
# with correlation-aware capital allocation.
# ------------------------------------------------------------
SYMBOLS: list[str] = ["BTC/USDT"]   # single-pair default; add e.g. "ETH/USDT"

# Per-pair config overrides (optional). Keys are symbols, values are dicts
# of config keys to override for that pair. Unset keys use the global defaults.
# Example: {"ETH/USDT": {"GRID_LEVELS": 4, "ORDER_SIZE_USDT": 30.0}}
PAIR_OVERRIDES: dict[str, dict] = {}

# Correlation lookback in hourly candles for portfolio allocation
CORRELATION_LOOKBACK = 168        # 7 days of hourly data

# Maximum combined correlation-adjusted exposure across all pairs.
# Highly correlated pairs (e.g. BTC + ETH, rho > 0.8) have their capital
# allocations reduced so total effective exposure doesn't exceed this.
MAX_PORTFOLIO_EXPOSURE = 1.0      # 1.0 = full equity; < 1.0 = more conservative

# ------------------------------------------------------------
# Grid shape
# ------------------------------------------------------------
GRID_LEVELS = 5               # buy/sell levels each side (fewer = more capital per level)
GRID_SPACING_PCT = 0.5        # base % distance between adjacent levels (must be >= fee floor)
SPACING_MIN_PCT = 0.3         # minimum vol-adjusted spacing (before fee floor)
SPACING_MAX_PCT = 5.0         # maximum vol-adjusted spacing
BASE_VOL = 0.80               # baseline annualized vol for spacing scaling (0.80 = 80%)

# ------------------------------------------------------------
# Fee / cost model — spacing MUST exceed this to have positive edge
# ------------------------------------------------------------
TAKER_FEE_PCT = 0.10          # exchange taker fee per side (0.10% on Binance)
SLIPPAGE_BPS = 5.0            # estimated slippage per fill in basis points
MIN_SPACING_COST_MULTIPLE = 1.5  # spacing must be >= this * round_trip_cost
#   round_trip_cost = 2 * TAKER_FEE_PCT + 2 * SLIPPAGE_BPS/100
#   with defaults: 2*0.10 + 2*0.05 = 0.30%, so min spacing = 0.90%

# ------------------------------------------------------------
# Order sizing — fraction of deployable capital per level
# Each buy level gets this fraction of deployable_capital as its USDT size.
# With 5 levels and 0.03 fraction: 5 × 3% = 15% of deployable used on buy side.
# ------------------------------------------------------------
ORDER_SIZE_FRACTION = 0.03     # 3% of deployable capital per level
ORDER_SIZE_MIN_USDT = 12.0     # hard floor (exchange minimums)
ORDER_SIZE_MAX_USDT = 500.0    # hard ceiling per order (safety cap)

# Manual override: if > 0, overrides fraction-based calculation.
ORDER_SIZE_USDT = 0.0          # 0 = use fraction-based sizing (recommended)
MIN_ORDER_USDT = 12.0          # reject orders below this (exchange minimum + fee viability)

# ------------------------------------------------------------
# Dynamic capital deployment
# (replaces static MAX_CAPITAL_DEPLOYED)
# ------------------------------------------------------------
DEPLOY_RATIO = 0.80           # target: use 80% of equity for the grid
DEPLOY_RATIO_MIN = 0.50       # floor during drawdowns
DEPLOY_RATIO_MAX = 0.90       # ceiling at peak performance
DRAWDOWN_DEPLOY_SCALE = True  # if True, ratio contracts linearly during drawdown

# ------------------------------------------------------------
# Risk limits
# ------------------------------------------------------------
MAX_DRAWDOWN_PCT = 8.0        # % drop from peak equity → halt
MAX_BASE_INVENTORY = 0.01     # absolute BTC ceiling regardless of equity
MAX_INVENTORY_FRACTION = 0.30 # max 30% of equity in BTC inventory (dynamic cap)
INVENTORY_WARN_PCT = 70.0     # at 70% of effective max inventory, bias toward selling
# On re-center while inventory is heavy, scale the number of buy levels by this
# ratio (relative to GRID_LEVELS sells). 0.5 → half as many buys as sells, so
# the grid leans into reducing existing inventory rather than accumulating more.
INVENTORY_HEAVY_BUY_RATIO = 0.5

# ------------------------------------------------------------
# Inventory unwind
# ------------------------------------------------------------
UNWIND_MAX_SLIPPAGE_PCT: float = 0.5   # max acceptable slippage % for unwind sell
UNWIND_TIMEOUT_SECONDS: int = 120       # seconds to wait for unwind fill before aborting

# ------------------------------------------------------------
# Grid re-centering
# ------------------------------------------------------------
RECENTER_DRIFT_PCT = 3.0      # re-center when price drifts this far from grid mid
RECENTER_COOLDOWN = 900       # minimum seconds between re-centers (increased to prevent bouncing)

# ------------------------------------------------------------
# Regime detection (simplified — vol + trend filter)
# ------------------------------------------------------------
VOL_WINDOW = 24               # hourly candles for realized vol
VOL_KILL_THRESHOLD = 1.50     # annualized vol above this → halt (reject threshold)
VOL_RESUME_THRESHOLD = 1.20   # hysteresis: vol must fall below this to resume
TREND_MA_FAST = 12            # fast MA period (hours)
TREND_MA_SLOW = 48            # slow MA period (hours)
TREND_STRENGTH_REJECT_PCT = 3.0   # if |fast - slow| / slow > this % → trending → no grid
TREND_STRENGTH_ACCEPT_PCT = 2.5   # hysteresis: trend must fall below this to resume
TREND_STRENGTH_PCT = TREND_STRENGTH_REJECT_PCT  # backwards-compat alias
REGIME_CHECK_INTERVAL = 3600  # seconds between regime re-evaluations


# ------------------------------------------------------------
# Exchange / OHLCV data
# ------------------------------------------------------------
OHLCV_TIMEFRAME = "1h"
OHLCV_LIMIT = 100

# ------------------------------------------------------------
# Resilience
# ------------------------------------------------------------
MAX_RETRY_ATTEMPTS = 3
RETRY_BASE_DELAY = 1.0
CIRCUIT_BREAKER_THRESHOLD = 5
CIRCUIT_BREAKER_WINDOW = 60.0
CIRCUIT_BREAKER_COOLDOWN = 300.0

# ------------------------------------------------------------
# Dry-run mode
# ------------------------------------------------------------
DRY_RUN = False

# ------------------------------------------------------------
# Notifications
# ------------------------------------------------------------
TELEGRAM_TOKEN = ""
TELEGRAM_CHAT_ID = ""

# ------------------------------------------------------------
# WebSocket fill detection
# ------------------------------------------------------------
USE_WEBSOCKET_FILLS = False    # enable WebSocket-based fill detection (supplements polling)

# ------------------------------------------------------------
# Poll interval
# ------------------------------------------------------------
POLL_INTERVAL = 30

# ------------------------------------------------------------
# Summary interval
# ------------------------------------------------------------
SUMMARY_INTERVAL_SECONDS = 21600  # 6 hours (was 86400 daily)

# ------------------------------------------------------------
# Logging
# ------------------------------------------------------------
LOG_MAX_BYTES = 10 * 1024 * 1024  # 10 MB per log file
LOG_BACKUP_COUNT = 5               # keep 5 rotated copies


# ============================================================
# Derived constants (computed, not user-set)
# ============================================================

def round_trip_cost_pct() -> float:
    """Total cost of a buy+sell round trip: 2 * fee + 2 * slippage."""
    return 2 * TAKER_FEE_PCT + 2 * (SLIPPAGE_BPS / 100)


def min_viable_spacing_pct() -> float:
    """Minimum grid spacing that yields positive expected edge after costs."""
    return round_trip_cost_pct() * MIN_SPACING_COST_MULTIPLE


# ============================================================
# Validation — call once at startup
# ============================================================

OVERRIDABLE_KEYS = {
    "VOL_KILL_THRESHOLD", "TREND_STRENGTH_PCT", "MAX_DRAWDOWN_PCT",
    "RECENTER_DRIFT_PCT", "RECENTER_COOLDOWN", "INVENTORY_WARN_PCT",
    "DEPLOY_RATIO", "DEPLOY_RATIO_MIN", "DEPLOY_RATIO_MAX",
    "ORDER_SIZE_FRACTION",
}


def apply_overrides(path: str = "config_override.json") -> list[str]:
    """
    Read config_override.json if it exists.
    For each key in OVERRIDABLE_KEYS found in the file, update the module-level variable.
    Returns list of keys that were updated (for logging).
    Ignores unknown keys with a WARNING log. Never overrides structural params.
    Raises ValueError if a value fails type validation.
    """
    import json
    import logging
    import os
    _logger = logging.getLogger(__name__)

    if not os.path.exists(path):
        return []

    try:
        with open(path) as f:
            overrides = json.load(f)
    except Exception as exc:
        _logger.error("Failed to read %s: %s", path, exc)
        return []

    import sys
    this_module = sys.modules[__name__]
    updated: list[str] = []

    for key, value in overrides.items():
        if key not in OVERRIDABLE_KEYS:
            _logger.warning("Config override: unknown or non-overridable key '%s' — ignored", key)
            continue

        current = getattr(this_module, key, None)
        if current is not None and not isinstance(value, type(current)):
            # Allow int → float promotion
            if isinstance(current, float) and isinstance(value, int):
                value = float(value)
            else:
                raise ValueError(
                    f"Config override type mismatch for '{key}': "
                    f"expected {type(current).__name__}, got {type(value).__name__}"
                )

        setattr(this_module, key, value)
        updated.append(key)
        _logger.info("Config override: %s = %s", key, value)

    return updated


def validate(starting_equity: float | None = None, btc_price: float | None = None) -> None:
    errors: list[str] = []

    # Basic bounds
    if GRID_LEVELS < 1:
        errors.append("GRID_LEVELS must be >= 1")
    if GRID_SPACING_PCT <= 0:
        errors.append("GRID_SPACING_PCT must be > 0")
    if ORDER_SIZE_USDT < 0:
        errors.append("ORDER_SIZE_USDT must be >= 0 (0 = fraction-based sizing)")
    if ORDER_SIZE_USDT > 0 and ORDER_SIZE_USDT < MIN_ORDER_USDT:
        errors.append(
            f"ORDER_SIZE_USDT ({ORDER_SIZE_USDT}) below MIN_ORDER_USDT ({MIN_ORDER_USDT})"
        )
    if ORDER_SIZE_FRACTION <= 0 or ORDER_SIZE_FRACTION > 1.0:
        errors.append("ORDER_SIZE_FRACTION must be between 0 (exclusive) and 1.0")
    if not (0 < MAX_DRAWDOWN_PCT < 100):
        errors.append("MAX_DRAWDOWN_PCT must be between 0 and 100")
    if MAX_BASE_INVENTORY <= 0:
        errors.append("MAX_BASE_INVENTORY must be > 0")
    if not (0 < DEPLOY_RATIO <= 1):
        errors.append("DEPLOY_RATIO must be between 0 and 1")
    if DEPLOY_RATIO_MIN >= DEPLOY_RATIO_MAX:
        errors.append("DEPLOY_RATIO_MIN must be < DEPLOY_RATIO_MAX")
    if RECENTER_DRIFT_PCT <= 0:
        errors.append("RECENTER_DRIFT_PCT must be > 0")

    # Fee-aware spacing: the critical economic viability check
    min_spacing = min_viable_spacing_pct()
    if GRID_SPACING_PCT < min_spacing:
        errors.append(
            f"GRID_SPACING_PCT ({GRID_SPACING_PCT:.3f}%) is below minimum viable "
            f"spacing ({min_spacing:.3f}%) given round-trip cost of "
            f"{round_trip_cost_pct():.3f}% × {MIN_SPACING_COST_MULTIPLE}x multiple. "
            f"Grid would have negative expected edge after fees."
        )

    # Fraction-based sizing: check total buy-side deployment
    if ORDER_SIZE_USDT == 0 and ORDER_SIZE_FRACTION > 0:
        total_buy_pct = GRID_LEVELS * ORDER_SIZE_FRACTION
        if total_buy_pct > 0.50:
            errors.append(
                f"GRID_LEVELS ({GRID_LEVELS}) × ORDER_SIZE_FRACTION ({ORDER_SIZE_FRACTION}) = "
                f"{total_buy_pct:.0%} of deployable capital on buy side alone. "
                f"This is dangerously aggressive. Reduce one or both."
            )
        if total_buy_pct < 0.02:
            import warnings
            warnings.warn(
                f"GRID_LEVELS ({GRID_LEVELS}) × ORDER_SIZE_FRACTION ({ORDER_SIZE_FRACTION}) = "
                f"{total_buy_pct:.0%} of deployable capital. Grid will be very thin.",
                stacklevel=2,
            )

    # OHLCV limit must be sufficient for volatility calculation
    if OHLCV_LIMIT < VOL_WINDOW + 1:
        errors.append(
            f"OHLCV_LIMIT ({OHLCV_LIMIT}) must be at least VOL_WINDOW + 1 ({VOL_WINDOW + 1}) "
            f"for realized volatility calculation"
        )

    # Dynamic checks when called with live data
    if starting_equity is not None and btc_price is not None and btc_price > 0:
        max_inv_value = MAX_BASE_INVENTORY * btc_price
        if max_inv_value > starting_equity * 0.5:
            errors.append(
                f"MAX_BASE_INVENTORY ({MAX_BASE_INVENTORY} BTC = "
                f"${max_inv_value:.0f} at ${btc_price:.0f}) exceeds 50% of "
                f"starting equity (${starting_equity:.0f}). "
                f"Reduce MAX_BASE_INVENTORY or increase account balance."
            )

        if ORDER_SIZE_USDT > 0 and ORDER_SIZE_USDT > starting_equity * 0.10:
            import warnings
            warnings.warn(
                f"ORDER_SIZE_USDT ({ORDER_SIZE_USDT}) is >{10}% of starting equity "
                f"({starting_equity:.0f}). Consider reducing it.",
                stacklevel=2,
            )

    if errors:
        raise ValueError(
            "Config validation failed:\n" + "\n".join(f"  - {e}" for e in errors)
        )
