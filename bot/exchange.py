"""
ccxt wrapper with:
  - Retry + circuit breaker on every call
  - Rate limit tracking via RateLimiter
  - fetch_order for confirmed fill status
  - fetch_ohlcv for regime detection
  - Balance validation (check base asset before placing sells)
  - Dry-run mode with bid/ask-based fill simulation
  - Event-hook abstraction: on_fill callback for WebSocket integration
"""
import logging
import os
import time
import uuid
from typing import Callable

import ccxt
import numpy as np
from dotenv import load_dotenv

from bot.rate_limiter import RateLimiter
from bot.resilience import CircuitBreaker, exchange_call_with_retry
from config import (
    CIRCUIT_BREAKER_COOLDOWN,
    CIRCUIT_BREAKER_THRESHOLD,
    CIRCUIT_BREAKER_WINDOW,
    MAX_RETRY_ATTEMPTS,
    RETRY_BASE_DELAY,
)

load_dotenv()

logger = logging.getLogger(__name__)

SYMBOL = "BTC/USDT"


# ---------------------------------------------------------------------------
# Dry-run order store
# ---------------------------------------------------------------------------

class _DryRunStore:
    def __init__(self, on_fill_cb=None):
        self._open: dict[str, dict] = {}
        self._closed: dict[str, dict] = {}
        self._on_fill_cb = on_fill_cb

    def add(self, order: dict) -> None:
        self._open[order["id"]] = order

    def cancel(self, order_id: str) -> None:
        order = self._open.pop(order_id, None)
        if order:
            order["status"] = "canceled"
            self._closed[order_id] = order

    def get(self, order_id: str) -> dict | None:
        return self._open.get(order_id) or self._closed.get(order_id)

    def open_orders(self, symbol: str) -> list[dict]:
        return [o for o in self._open.values() if o["symbol"] == symbol]

    def simulate_fills(self, bid: float, ask: float) -> list[dict]:
        filled = []
        for oid, order in list(self._open.items()):
            triggered = False
            if order["type"] == "limit":
                if order["side"] == "buy" and ask <= order["price"]:
                    triggered = True
                elif order["side"] == "sell" and bid >= order["price"]:
                    triggered = True

            if triggered:
                order["status"] = "closed"
                order["filled"] = order["amount"]
                order["average"] = order["price"]
                self._closed[oid] = order
                del self._open[oid]
                filled.append(order)
                logger.info(
                    "[DRY-RUN] Fill: %s %s @ %.2f",
                    order["side"], order["symbol"], order["price"],
                )
                if self._on_fill_cb:
                    self._on_fill_cb(order)
        return filled

    def make_order(
        self,
        side: str,
        order_type: str,
        amount: float,
        price: float,
        symbol: str,
        stop_price: float = 0.0,
    ) -> dict:
        oid = f"dry_{uuid.uuid4().hex[:8]}"
        order = {
            "id": oid,
            "symbol": symbol,
            "type": order_type,
            "side": side,
            "amount": amount,
            "price": price,
            "stopPrice": stop_price or None,
            "filled": 0.0,
            "remaining": amount,
            "status": "open",
            "trades": [],
            "timestamp": int(time.time() * 1000),
        }
        self.add(order)
        logger.info(
            "[DRY-RUN] Placed %s %s id=%s amt=%.6f price=%.2f",
            side, order_type, oid, amount, price,
        )
        return order


# ---------------------------------------------------------------------------
# Exchange
# ---------------------------------------------------------------------------

class Exchange:
    def __init__(self, dry_run: bool = False):
        self.dry_run = dry_run
        self._breaker = CircuitBreaker(
            threshold=CIRCUIT_BREAKER_THRESHOLD,
            window=CIRCUIT_BREAKER_WINDOW,
            cooldown=CIRCUIT_BREAKER_COOLDOWN,
        )
        self._rate_limiter = RateLimiter()

        # Event hook — set to a callable to receive fill notifications
        # Signature: on_fill(order_dict) → None
        # This is the integration point for WebSocket-driven fills.
        self.on_fill: Callable[[dict], None] | None = None

        self._fee_price_cache: dict[str, tuple[float, float]] = {}

        self._dry_store = _DryRunStore(on_fill_cb=lambda o: self._fire_on_fill(o)) if dry_run else None

        testnet = os.getenv("BINANCE_TESTNET", "true").lower() == "true"
        self.client = ccxt.binance({
            "apiKey": os.getenv("BINANCE_API_KEY"),
            "secret": os.getenv("BINANCE_SECRET"),
            "options": {"defaultType": "spot"},
        })
        if testnet:
            self.client.set_sandbox_mode(True)

        self._call(self.client.load_markets)

        mode = "DRY-RUN " if dry_run else ""
        net = "testnet" if testnet else "mainnet"
        logger.info("Exchange connected | %sBinance %s", mode, net)

    # ------------------------------------------------------------------
    # Market filter rounding (Binance PRICE_FILTER / LOT_SIZE / MIN_NOTIONAL)
    # ------------------------------------------------------------------

    def _market(self, symbol: str) -> dict:
        return self.client.markets[symbol]

    def round_price(self, symbol: str, price: float) -> float:
        return float(self.client.price_to_precision(symbol, price))

    def round_amount(self, symbol: str, amount: float) -> float:
        return float(self.client.amount_to_precision(symbol, amount))

    def min_notional(self, symbol: str) -> float:
        limits = self._market(symbol).get("limits", {})
        cost_min = (limits.get("cost") or {}).get("min")
        return float(cost_min) if cost_min else 5.0

    def _fire_on_fill(self, order: dict) -> None:
        if self.on_fill:
            try:
                self.on_fill(order)
            except Exception as exc:
                logger.warning("on_fill callback error: %s", exc)

    @property
    def rate_limiter(self) -> RateLimiter:
        return self._rate_limiter

    @property
    def circuit_breaker(self) -> CircuitBreaker:
        return self._breaker

    def _call(self, fn, *args, _weight: int = 1, **kwargs):
        self._rate_limiter.consume(weight=_weight)
        return exchange_call_with_retry(
            self._breaker, fn, *args,
            max_attempts=MAX_RETRY_ATTEMPTS,
            base_delay=RETRY_BASE_DELAY,
            **kwargs,
        )

    # ------------------------------------------------------------------
    # Balance & validation
    # ------------------------------------------------------------------

    def get_balance(self, asset: str = "USDT") -> float:
        balance = self._call(self.client.fetch_balance)
        return float(balance["free"].get(asset, 0.0))

    def validate_balances(self, symbol: str | list[str] = SYMBOL) -> dict:
        """
        Check that the account has sufficient assets for grid operation.

        Accepts a single symbol or a list of symbols.
          - Single symbol → returns {"usdt": float, "base": float, "base_asset": str}
          - List → returns {sym: {"usdt", "base", "base_asset"}, ...}

        Logs warnings if balances are critically low.
        """
        symbols = [symbol] if isinstance(symbol, str) else list(symbol)
        if not symbols:
            raise ValueError("validate_balances requires at least one symbol")

        balance = self._call(self.client.fetch_balance)
        usdt = float(balance["free"].get("USDT", 0.0))
        if usdt < 10.0:
            logger.warning("USDT balance very low: %.2f — grid will be limited", usdt)

        per_symbol: dict[str, dict] = {}
        for sym in symbols:
            base_asset = sym.split("/")[0]
            base = float(balance["free"].get(base_asset, 0.0))
            per_symbol[sym] = {"usdt": usdt, "base": base, "base_asset": base_asset}
            if base < 1e-6:
                logger.warning(
                    "No %s balance — initial sell orders will fail if price rises into them",
                    base_asset,
                )

        # Backwards-compatible shape when a single str is passed.
        if isinstance(symbol, str):
            return per_symbol[symbol]
        return per_symbol

    # ------------------------------------------------------------------
    # Price & market data
    # ------------------------------------------------------------------

    def get_price(self, symbol: str = SYMBOL) -> float:
        ticker = self._call(self.client.fetch_ticker, symbol)
        return float(ticker["last"])

    _FEE_PRICE_TTL_SECONDS = 60.0

    def get_price_cached(self, symbol: str) -> float:
        """
        Cached ticker lookup for fee-currency conversion. 60-second TTL keeps
        us from burning rate-limit weight on every BNB-fee record.
        """
        now = time.time()
        entry = self._fee_price_cache.get(symbol)
        if entry and now - entry[0] < self._FEE_PRICE_TTL_SECONDS:
            return entry[1]
        price = self.get_price(symbol)
        self._fee_price_cache[symbol] = (now, price)
        return price

    def get_bid_ask(self, symbol: str = SYMBOL) -> tuple[float, float]:
        ticker = self._call(self.client.fetch_ticker, symbol)
        bid = float(ticker.get("bid") or ticker["last"])
        ask = float(ticker.get("ask") or ticker["last"])
        return bid, ask

    def fetch_ohlcv(
        self, symbol: str = SYMBOL, timeframe: str = "1h", limit: int = 100
    ) -> np.ndarray:
        raw = self._call(self.client.fetch_ohlcv, symbol, timeframe, limit=limit, _weight=2)
        return np.array([float(bar[4]) for bar in raw])

    # ------------------------------------------------------------------
    # Orders
    # ------------------------------------------------------------------

    def place_limit_order(
        self, side: str, amount: float, price: float, symbol: str = SYMBOL,
    ) -> dict:
        if side not in ("buy", "sell"):
            raise ValueError(f"Invalid side '{side}'")

        # Respect Binance market filters. Rounding here rather than at the
        # call sites keeps it in one place and avoids PRICE_FILTER /
        # LOT_SIZE rejections. Markets are loaded at __init__.
        price = self.round_price(symbol, price)
        amount = self.round_amount(symbol, amount)

        if self.dry_run:
            return self._dry_store.make_order(side, "limit", amount, price, symbol)

        order = self._call(
            self.client.create_order,
            symbol=symbol, type="limit", side=side, amount=amount, price=price,
        )
        logger.info(
            "Placed %s limit | id=%s %s amt=%.6f price=%.2f",
            side, order["id"], symbol, amount, price,
        )
        return order

    def fetch_order(self, order_id: str, symbol: str = SYMBOL) -> dict:
        if self.dry_run:
            stored = self._dry_store.get(order_id)
            if stored:
                return stored
            return {"id": order_id, "status": "canceled", "filled": 0.0, "amount": 0.0}
        return self._call(self.client.fetch_order, order_id, symbol)

    def cancel_order(self, order_id: str, symbol: str = SYMBOL) -> dict:
        if self.dry_run:
            self._dry_store.cancel(order_id)
            logger.info("[DRY-RUN] Cancelled id=%s", order_id)
            return {"id": order_id}
        result = self._call(self.client.cancel_order, order_id, symbol)
        logger.info("Cancelled id=%s", order_id)
        return result

    def get_open_orders(self, symbol: str = SYMBOL) -> list[dict]:
        if self.dry_run:
            bid, ask = self.get_bid_ask(symbol)
            self._dry_store.simulate_fills(bid, ask)
            return self._dry_store.open_orders(symbol)
        return self._call(self.client.fetch_open_orders, symbol)
