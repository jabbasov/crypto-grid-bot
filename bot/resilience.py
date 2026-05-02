"""
Retry decorator and circuit breaker for all ccxt exchange calls.

Usage:
    breaker = CircuitBreaker()
    result  = exchange_call_with_retry(breaker, client.fetch_ticker, "BTC/USDT")
"""
import logging
import time

import ccxt

logger = logging.getLogger(__name__)

# Exceptions that are transient and safe to retry
_RETRYABLE = (
    ccxt.NetworkError,
    ccxt.RequestTimeout,
    ccxt.ExchangeNotAvailable,
    ccxt.DDoSProtection,
)


def exchange_call_with_retry(
    breaker: "CircuitBreaker",
    fn,
    *args,
    max_attempts: int = 3,
    base_delay: float = 1.0,
    **kwargs,
):
    """Call fn(*args, **kwargs) with retry + circuit breaker protection."""
    breaker.check()
    delay = base_delay
    last_exc: Exception | None = None

    for attempt in range(1, max_attempts + 1):
        try:
            result = fn(*args, **kwargs)
            breaker.record_success()
            return result
        except _RETRYABLE as exc:
            last_exc = exc
            breaker.record_failure()
            if attempt < max_attempts:
                logger.warning(
                    "%s: attempt %d/%d failed (%s) — retrying in %.1fs",
                    fn.__qualname__, attempt, max_attempts, type(exc).__name__, delay,
                )
                time.sleep(delay)
                delay = min(delay * 2, 30.0)
            else:
                logger.error(
                    "%s: all %d attempts failed — last error: %s",
                    fn.__qualname__, max_attempts, exc,
                )

    raise last_exc  # type: ignore[misc]


class CircuitBreaker:
    """
    Halts exchange calls after `threshold` consecutive failures within `window` seconds.
    Automatically resets after `cooldown` seconds.

    Based on the pattern described in Cartea, Jaimungal & Penalva (2015) for
    managing execution failures under adverse market conditions.
    """

    def __init__(
        self,
        threshold: int = 5,
        window: float = 60.0,
        cooldown: float = 300.0,
    ):
        self.threshold = threshold
        self.window = window
        self.cooldown = cooldown
        self._failures: list[float] = []
        self._open_until: float = 0.0

    @property
    def is_open(self) -> bool:
        return time.time() < self._open_until

    def check(self) -> None:
        """Raise RuntimeError if the circuit is open."""
        if self.is_open:
            remaining = self._open_until - time.time()
            raise RuntimeError(
                f"Circuit breaker OPEN — trading halted for {remaining:.0f}s more"
            )

    def record_success(self) -> None:
        self._failures.clear()

    def record_failure(self) -> None:
        now = time.time()
        self._failures = [t for t in self._failures if now - t < self.window]
        self._failures.append(now)
        if len(self._failures) >= self.threshold:
            self._open_until = now + self.cooldown
            logger.error(
                "Circuit breaker OPEN after %d failures in %.0fs — cooldown %.0fs",
                self.threshold, self.window, self.cooldown,
            )

    def status(self) -> dict:
        return {
            "is_open": self.is_open,
            "failure_count": len(self._failures),
            "open_until": self._open_until if self.is_open else None,
        }
