"""
Proactive rate limit tracking for Binance API.

Maintains a sliding window of request weights and sleeps when the budget
is nearly exhausted, rather than waiting for a 429 response.
"""
import collections
import logging
import time

logger = logging.getLogger(__name__)


class RateLimiter:
    def __init__(self, max_weight: int = 1100, window_seconds: int = 60):
        self._max_weight = max_weight
        self._window = window_seconds
        self._log: collections.deque[tuple[float, int]] = collections.deque()

    def consume(self, weight: int = 1) -> None:
        """
        Record consumption of `weight` units.
        If adding this weight would exceed max_weight within the current window,
        sleep until enough weight ages out, then record.
        """
        while True:
            now = time.time()
            self._purge(now)

            current = sum(w for _, w in self._log)
            if current + weight <= self._max_weight:
                self._log.append((now, weight))
                return

            # Need to wait until enough weight ages out
            oldest_ts = self._log[0][0]
            sleep_time = max(0.1, self._window - (now - oldest_ts) + 0.05)
            logger.warning(
                "Rate limit budget exhausted (%d + %d > %d) — sleeping %.1fs",
                current, weight, self._max_weight, sleep_time,
            )
            time.sleep(sleep_time)

    def remaining(self) -> int:
        """Return remaining weight budget in the current window."""
        self._purge(time.time())
        used = sum(w for _, w in self._log)
        return max(0, self._max_weight - used)

    def _purge(self, now: float) -> None:
        cutoff = now - self._window
        while self._log and self._log[0][0] < cutoff:
            self._log.popleft()
