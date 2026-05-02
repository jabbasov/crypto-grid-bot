"""Tests for RateLimiter — sliding window budget tracking."""
import time

import pytest

from bot.rate_limiter import RateLimiter


class TestRateLimiter:
    def test_consume_within_budget(self):
        rl = RateLimiter(max_weight=100, window_seconds=60)
        rl.consume(50)
        assert rl.remaining() == 50

    def test_remaining_decrements(self):
        rl = RateLimiter(max_weight=100, window_seconds=60)
        rl.consume(30)
        rl.consume(20)
        assert rl.remaining() == 50

    def test_budget_exhausted_blocks(self):
        """When budget is full, next consume must block until entries age out."""
        rl = RateLimiter(max_weight=10, window_seconds=0.3)
        rl.consume(10)  # exhaust budget
        assert rl.remaining() == 0

        start = time.time()
        rl.consume(5)  # must wait ~0.3s for old entries to age out
        elapsed = time.time() - start
        assert elapsed >= 0.2  # should have slept
        assert rl.remaining() >= 0
