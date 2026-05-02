"""
Regime detection — simplified, deterministic, no statsmodels dependency.

Replaces the ADF + Hurst approach (unstable on small samples) with two
direct, robust checks:

  1. Volatility filter — if realized vol exceeds VOL_KILL_THRESHOLD, halt.
     This is a hard safety check against extreme market conditions.

  2. Trend filter — if the fast MA has diverged from the slow MA by more than
     TREND_STRENGTH_PCT, the market is trending and grid trading has negative
     expected value. Reject until the MAs converge.

Both checks use only price data and simple moving averages. No p-values,
no fragile statistical tests, no optional dependencies.
"""
import logging

import numpy as np

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def realized_volatility(prices: np.ndarray, window: int = 24) -> float:
    """
    Annualized realized vol from log returns over the last `window` periods.
    Assumes hourly candles → sqrt(365 * 24) annualization factor.
    Returns decimal (0.80 = 80% annualized).
    """
    if len(prices) < window + 1:
        raise ValueError(
            f"realized_volatility needs {window + 1} prices, got {len(prices)}"
        )
    log_returns = np.diff(np.log(prices[-(window + 1):]))
    return float(np.std(log_returns) * np.sqrt(365 * 24))


def trend_strength(prices: np.ndarray, fast: int = 12, slow: int = 48) -> float:
    """
    Measure trend as |SMA_fast - SMA_slow| / SMA_slow * 100.
    Returns percentage divergence. Higher = stronger trend.
    Returns 0.0 if insufficient data.
    """
    if len(prices) < slow:
        return 0.0
    sma_fast = float(np.mean(prices[-fast:]))
    sma_slow = float(np.mean(prices[-slow:]))
    if sma_slow == 0:
        return 0.0
    return abs(sma_fast - sma_slow) / sma_slow * 100


def trend_direction(prices: np.ndarray, fast: int = 12, slow: int = 48) -> str:
    """Returns 'up', 'down', or 'neutral' based on MA crossover."""
    if len(prices) < slow:
        return "neutral"
    sma_fast = float(np.mean(prices[-fast:]))
    sma_slow = float(np.mean(prices[-slow:]))
    if sma_fast > sma_slow * 1.001:
        return "up"
    elif sma_fast < sma_slow * 0.999:
        return "down"
    return "neutral"


# ---------------------------------------------------------------------------
# RegimeDetector
# ---------------------------------------------------------------------------

class RegimeDetector:
    """
    Determines whether the market is suitable for grid trading.

    Checks (in order):
      1. Vol kill — realized vol > reject threshold → halt; must fall below
         resume threshold to re-enable trading (hysteresis prevents flapping
         when vol sits on the boundary).
      2. Trend filter — MA divergence > reject threshold → reject; must fall
         below accept threshold to resume.
      3. Otherwise → trade allowed.

    All decisions are deterministic and explainable.
    """

    def __init__(
        self,
        vol_window: int = 24,
        vol_kill_threshold: float = 1.50,
        vol_resume_threshold: float | None = None,
        trend_ma_fast: int = 12,
        trend_ma_slow: int = 48,
        trend_strength_reject_pct: float = 3.0,
        trend_strength_accept_pct: float | None = None,
        # Deprecated alias, retained for call-site compatibility.
        trend_strength_pct: float | None = None,
    ):
        self.vol_window = vol_window
        self.vol_kill_threshold = vol_kill_threshold
        # Resume defaults to 80% of the kill threshold if not provided.
        self.vol_resume_threshold = (
            vol_resume_threshold
            if vol_resume_threshold is not None
            else vol_kill_threshold * 0.80
        )
        self.ma_fast = trend_ma_fast
        self.ma_slow = trend_ma_slow
        reject = (
            trend_strength_reject_pct
            if trend_strength_pct is None
            else trend_strength_pct
        )
        self.trend_reject_pct = reject
        self.trend_accept_pct = (
            trend_strength_accept_pct
            if trend_strength_accept_pct is not None
            else reject * 0.85
        )
        if self.trend_accept_pct > self.trend_reject_pct:
            raise ValueError(
                "trend accept threshold must be <= reject threshold; "
                "otherwise hysteresis has no effect"
            )
        if self.vol_resume_threshold > self.vol_kill_threshold:
            raise ValueError(
                "vol resume threshold must be <= kill threshold"
            )
        # Tracks whether trading was allowed on the previous evaluation so we
        # can pick the tighter (reject) threshold when entering a new regime
        # and the looser (accept) threshold when already in it.
        self._prev_allowed = False

    def analyse(self, prices: np.ndarray) -> dict:
        """
        Run regime checks against a price series (hourly closes).

        Returns dict with:
          trade_allowed : bool
          vol_kill      : bool
          realized_vol  : float
          trend_pct     : float
          trend_dir     : str
          reason        : str (if blocked)
        """
        result: dict = {"trade_allowed": False, "vol_kill": False, "reason": ""}

        # 1. Realized volatility
        try:
            rv = realized_volatility(prices, self.vol_window)
        except ValueError as exc:
            result["reason"] = str(exc)
            logger.warning("Regime check skipped: %s", exc)
            return result

        result["realized_vol"] = rv

        # 2. Vol kill switch with hysteresis
        #   - Already allowed: stay allowed until vol breaches kill threshold.
        #   - Already blocked: require vol to fall below the tighter resume
        #     threshold before re-enabling. This prevents flapping when vol
        #     oscillates around a single boundary.
        vol_cap = (
            self.vol_kill_threshold if self._prev_allowed
            else self.vol_resume_threshold
        )
        if rv > vol_cap:
            result["vol_kill"] = True
            result["reason"] = f"Vol kill: {rv:.1%} > {vol_cap:.1%}"
            logger.warning(result["reason"])
            self._prev_allowed = False
            return result

        # 3. Trend filter with hysteresis (same logic as vol)
        ts = trend_strength(prices, self.ma_fast, self.ma_slow)
        td = trend_direction(prices, self.ma_fast, self.ma_slow)
        result["trend_pct"] = ts
        result["trend_dir"] = td

        trend_cap = (
            self.trend_reject_pct if self._prev_allowed
            else self.trend_accept_pct
        )
        if ts > trend_cap:
            result["reason"] = (
                f"Trending ({td}): MA divergence {ts:.2f}% > {trend_cap:.1f}%"
            )
            logger.warning(result["reason"])
            self._prev_allowed = False
            return result

        # All clear
        result["trade_allowed"] = True
        logger.info(
            "Regime OK | vol=%.1f%% | trend=%.2f%% (%s)",
            rv * 100, ts, td,
        )
        self._prev_allowed = True
        return result
