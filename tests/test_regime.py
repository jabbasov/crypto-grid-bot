"""Tests for RegimeDetector from bot/regime.py."""
import numpy as np
import pytest

from bot.regime import RegimeDetector, realized_volatility, trend_direction


class TestRegimeDetector:
    def _make_detector(self, **kwargs):
        defaults = dict(
            vol_window=24,
            vol_kill_threshold=1.50,
            trend_ma_fast=12,
            trend_ma_slow=48,
            trend_strength_pct=3.0,
        )
        defaults.update(kwargs)
        return RegimeDetector(**defaults)

    def test_vol_kill_triggered(self):
        """High-variance price series should trigger vol kill."""
        detector = self._make_detector(vol_kill_threshold=0.01)
        # Wild swings: alternating up/down by 10%
        prices = np.array([100.0 * (1.1 if i % 2 == 0 else 0.9) for i in range(100)])
        result = detector.analyse(prices)
        assert result["trade_allowed"] is False
        assert result["vol_kill"] is True

    def test_trend_blocks_trading(self):
        """Strongly trending (monotonically increasing) series should be blocked."""
        detector = self._make_detector(vol_kill_threshold=100.0, trend_strength_pct=1.0)
        # Strong uptrend: 1% growth per bar
        prices = np.array([100.0 * (1.01 ** i) for i in range(100)])
        result = detector.analyse(prices)
        assert result["trade_allowed"] is False
        assert result.get("trend_pct", 0) > 1.0

    def test_ranging_market_allows_trading(self):
        """Low-vol, mean-reverting series should allow trading."""
        detector = self._make_detector()
        # Flat with tiny noise
        rng = np.random.RandomState(42)
        prices = 100.0 + rng.normal(0, 0.01, 100)
        prices = np.abs(prices)  # ensure positive
        result = detector.analyse(prices)
        assert result["trade_allowed"] is True

    def test_trend_direction_up(self):
        prices = np.array([100.0 + i * 2.0 for i in range(50)])
        assert trend_direction(prices, fast=12, slow=48) == "up"

    def test_trend_direction_down(self):
        prices = np.array([200.0 - i * 2.0 for i in range(50)])
        assert trend_direction(prices, fast=12, slow=48) == "down"


class TestRegimeHysteresis:
    """Trend threshold uses a reject/accept pair so the state doesn't flip
    when trend strength sits right on the reject boundary."""

    @staticmethod
    def _prices_with_trend_strength(target_pct: float) -> np.ndarray:
        """
        Build a 48-bar price series whose trend_strength (mean of last 12 vs
        mean of last 48) equals `target_pct` percent. The fast window is the
        last 12 bars; the slow window is the full 48.

        We set the first 36 bars to 100.0 and the last 12 bars to a value P
        such that the strength works out exactly.
        """
        n = 48
        fast = 12
        base = 100.0
        # mean_slow = (36 * base + 12 * P) / 48 = base + (P - base) / 4
        # mean_fast = P
        # strength = (mean_fast - mean_slow) / mean_slow
        #          = 3 * (P - base) / (4 * base + P - base)
        #          = 3 * d / (3 * base + P)
        # Solving for P given target decimal t = target_pct / 100:
        #     3 * d = t * (3 * base + P)
        #     with d = P - base:
        #     3P - 3b = 3tb + tP
        #     P(3 - t) = 3b + 3tb = 3b(1 + t)
        #     P = 3b(1 + t) / (3 - t)
        t = target_pct / 100.0
        P = 3 * base * (1 + t) / (3 - t)
        return np.array([base] * (n - fast) + [P] * fast)

    def test_reject_then_accept_then_reject(self):
        """
        Walk trend strength with reject=3.0, accept=2.5. Hysteresis means:
          allowed → reject (3.0) gate applies
          blocked → accept (2.5) gate applies
        Start from an allowed regime (2.0):
          2.0  → allowed
          2.7  → allowed (below reject gate)
          3.1  → blocked (above reject gate)
          2.7  → blocked (still above accept gate — no flapping)
          2.4  → allowed (below accept gate)
          2.7  → allowed again (below reject gate)
          3.1  → blocked
        """
        det = RegimeDetector(
            vol_window=24,
            vol_kill_threshold=100.0,  # effectively disabled for this test
            trend_ma_fast=12,
            trend_ma_slow=48,
            trend_strength_reject_pct=3.0,
            trend_strength_accept_pct=2.5,
        )
        path = [
            (2.0, True),   # prime: allowed regime
            (2.7, True),   # below reject — stay allowed
            (3.1, False),  # above reject — block
            (2.7, False),  # above accept — stay blocked (the hysteresis test)
            (2.4, True),   # below accept — resume
            (2.7, True),   # below reject — still allowed
            (3.1, False),
        ]

        for target, expected_allowed in path:
            prices = self._prices_with_trend_strength(target)
            result = det.analyse(prices)
            assert result["trade_allowed"] is expected_allowed, (
                f"target={target}: expected allowed={expected_allowed}, "
                f"got {result}"
            )

    def test_vol_hysteresis(self):
        """Vol kill uses reject/resume thresholds. Once blocked, vol must
        fall below the tighter resume threshold to re-enable trading."""
        det = RegimeDetector(
            vol_window=24,
            vol_kill_threshold=1.0,
            vol_resume_threshold=0.6,
            trend_ma_fast=12,
            trend_ma_slow=48,
            trend_strength_reject_pct=100.0,  # effectively disabled
            trend_strength_accept_pct=100.0,
        )

        def prices_with_vol(vol: float) -> np.ndarray:
            import math
            sigma = vol / math.sqrt(365 * 24)
            prices = [100.0]
            for i in range(30):
                prices.append(prices[-1] * math.exp(sigma if i % 2 == 0 else -sigma))
            return np.array(prices)

        # Start calm — trading allowed.
        r = det.analyse(prices_with_vol(0.4))
        assert r["trade_allowed"] is True
        # Vol spikes above kill — blocked.
        r = det.analyse(prices_with_vol(1.05))
        assert r["trade_allowed"] is False
        assert r["vol_kill"] is True
        # Vol drops back to 0.8 — between resume (0.6) and kill (1.0). Because
        # we're blocked, the resume gate applies and we remain blocked.
        r = det.analyse(prices_with_vol(0.8))
        assert r["trade_allowed"] is False
        # Vol falls below resume — trading re-enabled.
        r = det.analyse(prices_with_vol(0.55))
        assert r["trade_allowed"] is True
        # Now back at 0.8 with the allowed state — kill threshold applies,
        # 0.8 < 1.0, so still allowed.
        r = det.analyse(prices_with_vol(0.8))
        assert r["trade_allowed"] is True
