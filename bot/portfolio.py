"""
Multi-pair portfolio management with correlation-aware capital allocation.

When running grids on multiple pairs (e.g. BTC/USDT + ETH/USDT), naively
splitting capital equally ignores the fact that correlated pairs amplify
drawdown risk. This module computes pairwise correlations from recent price
data and scales each pair's capital allocation inversely with its average
correlation to the portfolio.

Design:
  - Equal-weight baseline: each pair gets 1/N of deployable capital.
  - Correlation penalty: pairs with high avg correlation to other pairs
    have their allocation reduced. Uncorrelated pairs get a bonus.
  - The total allocation is normalised to not exceed MAX_PORTFOLIO_EXPOSURE
    times total equity.
  - Allocations are recalculated periodically (at regime-check cadence).
"""
import logging

import numpy as np

import config as cfg

logger = logging.getLogger(__name__)


class PortfolioAllocator:
    """
    Manages capital allocation across multiple trading pairs.

    Usage:
        allocator = PortfolioAllocator(symbols, exchange)
        allocations = allocator.compute_allocations(total_equity)
        # allocations = {"BTC/USDT": 250.0, "ETH/USDT": 200.0}
    """

    def __init__(self, symbols: list[str], exchange):
        self.symbols = symbols
        self.exchange = exchange
        self._correlation_matrix: np.ndarray | None = None
        self._allocations: dict[str, float] = {}

    @property
    def allocations(self) -> dict[str, float]:
        return self._allocations.copy()

    def compute_allocations(self, total_equity: float) -> dict[str, float]:
        """
        Compute capital allocation per pair based on correlation structure.
        Returns a dict of symbol → deployable USDT for that pair's grid.
        """
        n = len(self.symbols)

        if n <= 1:
            # Single pair — no correlation adjustment needed
            alloc = total_equity * cfg.DEPLOY_RATIO * cfg.MAX_PORTFOLIO_EXPOSURE
            self._allocations = {self.symbols[0]: alloc}
            return self._allocations

        # Fetch correlation matrix
        try:
            self._correlation_matrix = self._compute_correlation_matrix()
        except Exception as exc:
            logger.warning(
                "Correlation matrix computation failed: %s — using equal weights", exc,
            )
            self._correlation_matrix = None

        if self._correlation_matrix is not None:
            weights = self._correlation_adjusted_weights(self._correlation_matrix)
        else:
            weights = np.ones(n) / n

        # Scale to total deployable capital
        deployable = total_equity * cfg.DEPLOY_RATIO * cfg.MAX_PORTFOLIO_EXPOSURE
        self._allocations = {
            sym: round(float(w * deployable), 2)
            for sym, w in zip(self.symbols, weights)
        }

        logger.info(
            "Portfolio allocations: %s (total=%.2f USDT)",
            self._allocations, sum(self._allocations.values()),
        )
        return self._allocations

    def _compute_correlation_matrix(self) -> np.ndarray:
        """Fetch OHLCV for all symbols and compute pairwise correlation of returns."""
        lookback = cfg.CORRELATION_LOOKBACK
        returns_list = []

        for sym in self.symbols:
            prices = self.exchange.fetch_ohlcv(sym, cfg.OHLCV_TIMEFRAME, lookback)
            if len(prices) < 10:
                raise ValueError(f"Insufficient price data for {sym}: {len(prices)} bars")
            log_returns = np.diff(np.log(prices))
            returns_list.append(log_returns)

        # Align lengths (different symbols may have slightly different bar counts)
        min_len = min(len(r) for r in returns_list)
        aligned = np.array([r[-min_len:] for r in returns_list])

        corr = np.corrcoef(aligned)
        logger.debug("Correlation matrix:\n%s", corr)
        return corr

    @staticmethod
    def _correlation_adjusted_weights(corr_matrix: np.ndarray) -> np.ndarray:
        """
        Compute weights inversely proportional to average correlation.

        Each pair's weight is inversely proportional to its average absolute
        correlation with all other pairs. More correlated pairs get less capital;
        uncorrelated pairs get more.

        Returns normalised weight array summing to 1.0.

        NOTE: With N=2 pairs, both share the same off-diagonal correlation
        value, so average |corr| is identical for both and the weights
        collapse to 50/50 regardless of how correlated they are. This
        function only meaningfully differentiates capital with 3+ pairs.
        For N=2 the correlation signal is only used as an overall "scale
        down exposure" lever via MAX_PORTFOLIO_EXPOSURE rather than to
        unbalance allocations between the two pairs.
        """
        n = corr_matrix.shape[0]
        if n <= 1:
            return np.array([1.0])

        # Average absolute correlation for each pair (excluding self-correlation)
        avg_corr = np.zeros(n)
        for i in range(n):
            others = [abs(corr_matrix[i, j]) for j in range(n) if i != j]
            avg_corr[i] = np.mean(others) if others else 0.0

        # Inverse correlation weighting: less correlated → more weight
        # Add small epsilon to avoid division by zero
        inv_corr = 1.0 / (avg_corr + 0.01)
        weights = inv_corr / inv_corr.sum()

        return weights

    def get_pair_config(self, symbol: str) -> dict:
        """
        Get effective config for a specific pair, merging global defaults
        with any per-pair overrides from config.PAIR_OVERRIDES.
        """
        overrides = cfg.PAIR_OVERRIDES.get(symbol, {})
        return overrides

    def status(self) -> dict:
        """Return current allocation state for health reporting."""
        return {
            "symbols": self.symbols,
            "allocations": self._allocations,
            "correlation_matrix": (
                self._correlation_matrix.tolist()
                if self._correlation_matrix is not None else None
            ),
        }
