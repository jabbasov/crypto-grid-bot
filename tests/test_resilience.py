"""Tests for CircuitBreaker and retry logic from bot/resilience.py."""
import pytest
from unittest.mock import patch, MagicMock

import ccxt

from bot.resilience import CircuitBreaker, exchange_call_with_retry


class TestCircuitBreaker:
    def test_circuit_opens_after_threshold_failures(self):
        cb = CircuitBreaker(threshold=3, window=60.0, cooldown=300.0)
        for _ in range(3):
            cb.record_failure()
        assert cb.is_open is True

    def test_circuit_rejects_calls_when_open(self):
        cb = CircuitBreaker(threshold=2, window=60.0, cooldown=300.0)
        cb.record_failure()
        cb.record_failure()
        assert cb.is_open is True
        with pytest.raises(RuntimeError, match="Circuit breaker OPEN"):
            cb.check()

    def test_circuit_closes_after_cooldown(self):
        cb = CircuitBreaker(threshold=2, window=60.0, cooldown=10.0)
        cb.record_failure()
        cb.record_failure()
        assert cb.is_open is True

        # Advance time past cooldown
        with patch("bot.resilience.time.time", return_value=cb._open_until + 1):
            assert cb.is_open is False
            cb.check()  # should not raise

    def test_success_clears_failures(self):
        cb = CircuitBreaker(threshold=3, window=60.0, cooldown=300.0)
        cb.record_failure()
        cb.record_failure()
        cb.record_success()
        cb.record_failure()
        # Only 1 failure after success, should not be open
        assert cb.is_open is False


class TestRetry:
    def test_retry_succeeds_on_second_attempt(self):
        cb = CircuitBreaker(threshold=10, window=60.0, cooldown=300.0)
        fn = MagicMock(side_effect=[ccxt.NetworkError("timeout"), 42])
        fn.__qualname__ = "mock_fn"

        with patch("bot.resilience.time.sleep"):
            result = exchange_call_with_retry(cb, fn, max_attempts=3, base_delay=0.1)

        assert result == 42
        assert fn.call_count == 2

    def test_all_retries_exhausted_raises(self):
        cb = CircuitBreaker(threshold=10, window=60.0, cooldown=300.0)
        fn = MagicMock(side_effect=ccxt.NetworkError("timeout"))
        fn.__qualname__ = "mock_fn"

        with patch("bot.resilience.time.sleep"):
            with pytest.raises(ccxt.NetworkError):
                exchange_call_with_retry(cb, fn, max_attempts=3, base_delay=0.1)

        assert fn.call_count == 3
