"""
GridBot v2 — fee-aware, re-centering, no per-level stop-losses.

Key changes from v1:
  - Stop-loss linkage removed entirely. Risk is controlled at portfolio level
    via drawdown halt + inventory caps (risk.py), not per-order stops.
  - Grid spacing is enforced to exceed fee floor at construction time.
  - Re-centering: when price drifts beyond RECENTER_DRIFT_PCT from grid mid,
    all orders are cancelled and the grid is rebuilt around current price.
  - Inventory-biased placement: when inventory is heavy, buy-side orders are
    skipped and only sell-side (reducing) orders are placed.
  - Persisted state includes grid midpoint and spacing for full reconstruction.
"""
import json
import logging
import os
import threading
import time
from dataclasses import asdict, dataclass

import config as cfg
from bot.exchange import Exchange
from bot.ledger import ExecutionLedger
from bot.regime import RegimeDetector
from bot.risk import RiskManager
from bot.sizing import enforce_min_spacing, volatility_adjusted_spacing

logger = logging.getLogger(__name__)

STATE_FILE = os.path.join("logs", "grid_state.json")


@dataclass
class GridLevel:
    side: str        # "buy" | "sell"
    price: float
    amount: float
    order_id: str | None = None
    filled: bool = False


class GridBot:
    def __init__(
        self,
        exchange: Exchange,
        risk: RiskManager,
        regime: RegimeDetector | None = None,
    ):
        self.exchange = exchange
        self.risk = risk
        self.regime = regime or RegimeDetector()
        self.ledger = ExecutionLedger()

        self.levels: list[GridLevel] = []
        self.open_orders: dict[str, GridLevel] = {}

        self._active_spacing_pct: float = cfg.GRID_SPACING_PCT
        self._grid_mid_price: float = 0.0
        self._last_recenter_time: float = 0.0
        self._drift_confirm_count: int = 0

        # Guards state mutated by both the poll loop and the WebSocket thread.
        # Re-entrant: recenter() → sync_fills() → cancel_all() etc. all need the lock.
        self._lock = threading.RLock()

    # ------------------------------------------------------------------
    # Market rounding — thin adapters so tests with mocked exchanges still
    # work. Production Exchange always implements these.
    # ------------------------------------------------------------------

    def _round_price(self, price: float) -> float:
        rounder = getattr(self.exchange, "round_price", None)
        if rounder is None:
            return round(price, 2)
        try:
            return float(rounder(cfg.SYMBOL, price))
        except Exception:
            return round(price, 2)

    def _round_amount(self, amount: float) -> float:
        rounder = getattr(self.exchange, "round_amount", None)
        if rounder is None:
            return round(amount, 6)
        try:
            return float(rounder(cfg.SYMBOL, amount))
        except Exception:
            return round(amount, 6)

    def _min_notional(self) -> float:
        getter = getattr(self.exchange, "min_notional", None)
        if getter is None:
            return 0.0
        try:
            return float(getter(cfg.SYMBOL))
        except Exception:
            return 0.0

    def _ledger_record(self, order: dict):
        """
        Route record_from_exchange through a cached BNB-price lookup so fees
        paid in a non-quote asset get converted to USDT.
        """
        lookup = getattr(self.exchange, "get_price_cached", None)
        return self.ledger.record_from_exchange(order, price_lookup=lookup)

    # ------------------------------------------------------------------
    # Startup reconciliation
    # ------------------------------------------------------------------

    def reconcile_on_startup(self) -> dict:
        """
        Reconcile local state against live exchange state on startup.
        Handles fills that occurred while offline, orphan orders, and
        orders that were externally cancelled. Places counter orders for
        confirmed fills to keep the grid intact.
        """
        with self._lock:
            if not self.open_orders:
                logger.info("Reconciliation skipped — no saved orders")
                return {"fills_recorded": 0, "orphans_cancelled": 0, "removed": 0, "open_orders_after": 0}

            live_orders = self.exchange.get_open_orders(cfg.SYMBOL)
            live_ids = {o["id"] for o in live_orders}

            fills_recorded = 0
            orphans_cancelled = 0
            removed = 0
            filled_levels: list[tuple[GridLevel, float]] = []

            # Check local orders against exchange
            for order_id in list(self.open_orders.keys()):
                if order_id in live_ids:
                    continue

                try:
                    order_status = self.exchange.fetch_order(order_id, cfg.SYMBOL)
                except Exception as exc:
                    logger.warning(
                        "Reconciliation: order %s unknown to exchange (%s) — removing",
                        order_id, exc,
                    )
                    level = self.open_orders[order_id]
                    if level.side == "buy":
                        self.risk.release_capital(level.price * level.amount)
                    del self.open_orders[order_id]
                    removed += 1
                    continue

                status = order_status.get("status", "unknown")
                level = self.open_orders[order_id]

                if status == "closed":
                    filled_amount = float(order_status.get("filled") or level.amount)
                    fill_price = float(order_status.get("average") or level.price)
                    new_trades = self._ledger_record(order_status)
                    # Capital release for buy fills happens inside record_fill —
                    # do NOT release here too or capital_deployed double-counts down.
                    if new_trades:
                        for trade in new_trades:
                            self.risk.record_fill(
                                trade.side, trade.price, trade.amount,
                                trade_id=trade.trade_id,
                            )
                    else:
                        self.risk.record_fill(level.side, fill_price, filled_amount)
                    del self.open_orders[order_id]
                    filled_levels.append((level, filled_amount))
                    fills_recorded += 1
                    logger.info(
                        "Reconciliation fill: %s id=%s @ %.2f (%.6f BTC)",
                        level.side, order_id, level.price, filled_amount,
                    )
                elif status in ("canceled", "expired", "rejected"):
                    if level.side == "buy":
                        self.risk.release_capital(level.price * level.amount)
                    del self.open_orders[order_id]
                    removed += 1
                    logger.warning(
                        "Reconciliation: order %s was %s — removing", order_id, status,
                    )
                else:
                    logger.debug(
                        "Reconciliation: order %s status=%s — keeping", order_id, status,
                    )

            # Cancel orphan orders on exchange not in local state
            for order_id in live_ids:
                if order_id not in self.open_orders:
                    logger.warning(
                        "Orphan order on exchange not in local state: %s — cancelling",
                        order_id,
                    )
                    try:
                        self.exchange.cancel_order(order_id, cfg.SYMBOL)
                    except Exception as exc:
                        logger.warning("Could not cancel orphan %s: %s", order_id, exc)
                    orphans_cancelled += 1

            # Place counter orders for confirmed fills
            for level, filled_amount in filled_levels:
                self.replace_level(level, filled_amount)

            self.save_state()
            summary = {
                "fills_recorded": fills_recorded,
                "orphans_cancelled": orphans_cancelled,
                "removed": removed,
                "open_orders_after": len(self.open_orders),
            }
            logger.info("Reconciliation complete: %s", summary)
            return summary

    # ------------------------------------------------------------------
    # Regime check
    # ------------------------------------------------------------------

    def regime_allows_trading(self) -> tuple[bool, dict]:
        try:
            prices = self.exchange.fetch_ohlcv(cfg.SYMBOL, cfg.OHLCV_TIMEFRAME, cfg.OHLCV_LIMIT)
        except Exception as exc:
            logger.error("OHLCV fetch failed for regime check: %s", exc)
            return False, {"reason": str(exc), "realized_vol": None}
        result = self.regime.analyse(prices)
        return result["trade_allowed"], result

    # ------------------------------------------------------------------
    # Grid construction (fee-aware, inventory-biased)
    # ------------------------------------------------------------------

    def build_grid(
        self, mid_price: float, realized_vol: float | None = None
    ) -> list[GridLevel]:
        """
        Build grid levels around mid_price.
        Spacing is vol-adjusted then fee-floor enforced.
        Order size comes from risk.current_order_size().
        """
        with self._lock:
            if realized_vol is not None:
                spacing_pct = volatility_adjusted_spacing(
                    base_spacing_pct=cfg.GRID_SPACING_PCT,
                    realized_vol=realized_vol,
                    base_vol=cfg.BASE_VOL,
                    min_pct=cfg.SPACING_MIN_PCT,
                    max_pct=cfg.SPACING_MAX_PCT,
                )
            else:
                spacing_pct = enforce_min_spacing(cfg.GRID_SPACING_PCT)

            self._active_spacing_pct = spacing_pct
            self._grid_mid_price = mid_price
            spacing = spacing_pct / 100

            order_size = self.risk.current_order_size()
            raw_amount = order_size / mid_price
            amount = self._round_amount(raw_amount)
            min_notional = self._min_notional()
            levels: list[GridLevel] = []
            rejected = 0

            inventory_heavy = self.risk.inventory_is_heavy()
            buy_levels = max(1, int(cfg.GRID_LEVELS * cfg.INVENTORY_HEAVY_BUY_RATIO)) \
                if inventory_heavy else cfg.GRID_LEVELS

            def _append(side: str, raw_price: float) -> None:
                nonlocal rejected
                price = self._round_price(raw_price)
                notional = price * amount
                if notional < min_notional:
                    rejected += 1
                    logger.debug(
                        "Level %s @ %.2f rejected (notional %.2f < min %.2f)",
                        side, price, notional, min_notional,
                    )
                    return
                levels.append(GridLevel(side, price, amount))

            for i in range(1, cfg.GRID_LEVELS + 1):
                if i <= buy_levels:
                    _append("buy", mid_price * (1 - spacing * i))
                _append("sell", mid_price * (1 + spacing * i))

            levels.sort(key=lambda l: l.price)
            self.levels = levels
            if rejected:
                logger.warning(
                    "Build grid: %d level(s) rejected for sub-min-notional (%.2f)",
                    rejected, min_notional,
                )
            logger.info(
                "Grid built: %d levels around %.2f | spacing=%.3f%% | size=%.2f USDT%s",
                len(levels), mid_price, spacing_pct, order_size,
                " | inventory_heavy (asymmetric)" if inventory_heavy else "",
            )
            return levels

    # ------------------------------------------------------------------
    # Order placement (inventory-aware)
    # ------------------------------------------------------------------

    def place_grid(self) -> None:
        """Place grid orders, respecting dynamic capital cap and inventory bias."""
        with self._lock:
            inventory_heavy = self.risk.inventory_is_heavy()

            for level in self.levels:
                # When inventory is heavy, skip buy-side (accumulating) orders
                if inventory_heavy and level.side == "buy":
                    logger.debug("Inventory heavy — skipping buy @ %.2f", level.price)
                    continue

                if not self.risk.order_allowed(level.price, level.amount, level.side):
                    continue

                order = self.exchange.place_limit_order(
                    level.side, level.amount, level.price, cfg.SYMBOL
                )
                level.order_id = order["id"]
                self.open_orders[order["id"]] = level

                # Reserve capital for buy orders
                if level.side == "buy":
                    cost = level.amount * level.price
                    self.risk.reserve_capital(cost)

            logger.info(
                "Grid placed | capital_deployed=%.2f / %.2f USDT",
                self.risk.capital_deployed, self.risk.deployable_capital(),
            )
            self._persist()

    # ------------------------------------------------------------------
    # Re-centering
    # ------------------------------------------------------------------

    DRIFT_CONFIRM_REQUIRED = 2

    def needs_recenter(self, current_price: float) -> bool:
        """True if price has drifted beyond RECENTER_DRIFT_PCT for 2+ consecutive cycles."""
        if self._grid_mid_price <= 0:
            self._drift_confirm_count = 0
            return False

        drift_pct = abs(current_price - self._grid_mid_price) / self._grid_mid_price * 100

        if drift_pct >= cfg.RECENTER_DRIFT_PCT:
            elapsed = time.time() - self._last_recenter_time
            if elapsed < cfg.RECENTER_COOLDOWN:
                logger.debug("Drift exceeds threshold but cooldown not elapsed (%.0fs)", elapsed)
                self._drift_confirm_count = 0
                return False

            self._drift_confirm_count += 1
            if self._drift_confirm_count >= self.DRIFT_CONFIRM_REQUIRED:
                logger.info(
                    "Price drift %.2f%% confirmed for %d cycles — re-center needed",
                    drift_pct, self._drift_confirm_count,
                )
                self._drift_confirm_count = 0
                return True
            else:
                logger.info("Price drift %.2f%% — confirming (%d/%d)", drift_pct, self._drift_confirm_count, self.DRIFT_CONFIRM_REQUIRED)
                return False
        else:
            self._drift_confirm_count = 0
            return False

    def recenter(self, new_mid: float, realized_vol: float | None = None) -> None:
        """Cancel all orders and rebuild grid around new_mid."""
        with self._lock:
            logger.info("RE-CENTERING grid: %.2f → %.2f", self._grid_mid_price, new_mid)
            self.sync_fills()  # capture any in-flight fills before destroying the grid
            self.cancel_all()
            self.build_grid(new_mid, realized_vol=realized_vol)
            self.place_grid()
            self._last_recenter_time = time.time()

    # ------------------------------------------------------------------
    # Fill handling — execution-based, no stop-loss linkage
    # ------------------------------------------------------------------

    def sync_fills(self) -> None:
        with self._lock:
            if not self.open_orders:
                return

            live_ids = {o["id"] for o in self.exchange.get_open_orders(cfg.SYMBOL)}
            changed = False

            for order_id, level in list(self.open_orders.items()):
                if order_id in live_ids:
                    continue

                try:
                    order_status = self.exchange.fetch_order(order_id, cfg.SYMBOL)
                except Exception as exc:
                    logger.warning("Could not fetch order %s: %s — skip", order_id, exc)
                    continue

                status = order_status.get("status", "unknown")

                if status == "closed":
                    filled_amount = float(order_status.get("filled") or level.amount)
                    fill_price = float(order_status.get("average") or level.price)
                    new_trades = self._ledger_record(order_status)
                    del self.open_orders[order_id]
                    level.filled = True
                    logger.info(
                        "Fill: %s id=%s @ %.2f (%.6f BTC)",
                        level.side, order_id, level.price, filled_amount,
                    )
                    # record_fill is the single home for buy-side capital release.
                    for trade in new_trades:
                        self.risk.record_fill(trade.side, trade.price, trade.amount, trade_id=trade.trade_id)
                    self.replace_level(level, filled_amount)
                    changed = True

                elif status in ("canceled", "expired", "rejected"):
                    if level.side == "buy":
                        self.risk.release_capital(level.price * level.amount)
                    del self.open_orders[order_id]
                    logger.warning("Order %s was %s externally — removed", order_id, status)
                    changed = True

                else:
                    logger.debug("Order %s status=%s — re-check next cycle", order_id, status)

            if changed:
                self._persist()

    def handle_external_fill(self, order: dict) -> None:
        """
        Process a fill delivered from an external source (e.g. WebSocket).
        Routes through the same locked code path as sync_fills so the two
        sources cannot race on open_orders, risk, or ledger mutations.
        """
        with self._lock:
            order_id = str(order.get("id", ""))
            if order_id not in self.open_orders:
                # Unknown order — the polling sync_fills path will catch any
                # fills once we see them. We still let the ledger dedupe.
                self._ledger_record(order)
                return

            level = self.open_orders[order_id]
            new_trades = self._ledger_record(order)
            for trade in new_trades:
                self.risk.record_fill(
                    trade.side, trade.price, trade.amount, trade_id=trade.trade_id,
                )

            if order.get("status") == "closed":
                filled_amount = float(order.get("filled") or level.amount)
                # record_fill (above, via _ledger_record → record_fill loop) is
                # the single home for buy-side capital release.
                del self.open_orders[order_id]
                self.replace_level(level, filled_amount)
                self._persist()

    def replace_level(self, filled: GridLevel, filled_amount: float) -> None:
        """
        Place a counter order one spacing unit away from a filled level.
        Public because both the poll loop (sync_fills) and the WebSocket path
        (handle_external_fill) need to call it after a confirmed fill. No
        stop-loss attachment — portfolio-level risk is handled by RiskManager.
        Callers must already hold self._lock (all internal callers do).
        """
        with self._lock:
            spacing = self._active_spacing_pct / 100

            if filled.side == "buy":
                new_price = self._round_price(filled.price * (1 + spacing))
                new_side = "sell"
            else:
                new_price = self._round_price(filled.price * (1 - spacing))
                new_side = "buy"

            if not self.risk.order_allowed(new_price, filled_amount, new_side):
                logger.warning("Risk blocked replacement %s @ %.2f", new_side, new_price)
                return

            order = self.exchange.place_limit_order(new_side, filled_amount, new_price, cfg.SYMBOL)
            new_level = GridLevel(new_side, new_price, filled_amount, order_id=order["id"])
            self.open_orders[order["id"]] = new_level

            # Reserve capital for buy replacements
            if new_side == "buy":
                self.risk.reserve_capital(new_price * filled_amount)

            logger.info("Replacement %s @ %.2f", new_side, new_price)

    # ------------------------------------------------------------------
    # State persistence (includes grid params for full reconstruction)
    # ------------------------------------------------------------------

    def save_state(self) -> None:
        with self._lock:
            # drift_confirm_count is intentionally NOT persisted: it's pure
            # runtime state and a stale "1/2 confirmed" loaded from a state
            # file written days ago could trigger an immediate recenter on
            # startup before drift has been re-confirmed in the new session.
            state = {
                "open_orders": {oid: asdict(lv) for oid, lv in self.open_orders.items()},
                "active_spacing_pct": self._active_spacing_pct,
                "grid_mid_price": self._grid_mid_price,
                "last_recenter_time": self._last_recenter_time,
            }
            tmp = STATE_FILE + ".tmp"
            with open(tmp, "w") as f:
                json.dump(state, f, indent=2)
            os.replace(tmp, STATE_FILE)
            logger.debug("State saved (%d orders)", len(self.open_orders))

    def load_state(self) -> bool:
        if not os.path.exists(STATE_FILE):
            return False
        try:
            with open(STATE_FILE) as f:
                state = json.load(f)
            self.open_orders = {
                oid: GridLevel(**data)
                for oid, data in state.get("open_orders", {}).items()
            }
            self._active_spacing_pct = state.get("active_spacing_pct", cfg.GRID_SPACING_PCT)
            self._grid_mid_price = state.get("grid_mid_price", 0.0)
            self._last_recenter_time = state.get("last_recenter_time", 0.0)
            # Always reset drift confirmation on load — see save_state for why.
            self._drift_confirm_count = 0
            if not self.open_orders or self._grid_mid_price <= 0:
                logger.info("Saved state empty or invalid — starting fresh")
                self.open_orders = {}
                self._grid_mid_price = 0.0
                return False
            logger.info("State loaded: %d orders, mid=%.2f", len(self.open_orders), self._grid_mid_price)
            return True
        except Exception as exc:
            logger.error("State load failed: %s — starting fresh", exc)
            return False

    def _persist(self) -> None:
        try:
            self.save_state()
            self.risk.save_state()
        except Exception as exc:
            logger.warning("State persist failed: %s", exc)

    # ------------------------------------------------------------------
    # Teardown
    # ------------------------------------------------------------------

    def cancel_all(self) -> None:
        """
        Cancel all open orders. Handles the race where an order fills
        during cancellation by routing through the same fill-handling path
        as sync_fills.
        """
        with self._lock:
            for order_id in list(self.open_orders.keys()):
                level = self.open_orders[order_id]
                try:
                    self.exchange.cancel_order(order_id, cfg.SYMBOL)
                    # Cancellation succeeded — release reserved capital for buys
                    if level.side == "buy":
                        self.risk.release_capital(level.price * level.amount)
                    del self.open_orders[order_id]
                except Exception as exc:
                    # Could be OrderNotFound (filled in flight) or a transient error.
                    # Confirm via fetch_order before deciding.
                    logger.warning("Cancel failed for %s: %s — checking actual status", order_id, exc)
                    try:
                        status = self.exchange.fetch_order(order_id, cfg.SYMBOL)
                    except Exception as exc2:
                        logger.error("Cannot determine status of %s after failed cancel: %s", order_id, exc2)
                        # Leave it in open_orders so the next sync_fills cycle handles it
                        continue

                    if status.get("status") == "closed":
                        # It filled during cancel — process the fill.
                        # record_fill is the single home for buy-side capital
                        # release; do not also release here.
                        filled_amount = float(status.get("filled") or level.amount)
                        fill_price = float(status.get("average") or level.price)
                        new_trades = self._ledger_record(status)
                        if new_trades:
                            for trade in new_trades:
                                self.risk.record_fill(
                                    trade.side, trade.price, trade.amount,
                                    trade_id=trade.trade_id,
                                )
                        else:
                            self.risk.record_fill(level.side, fill_price, filled_amount)
                        logger.info("Order %s filled during cancel — recorded", order_id)
                    elif status.get("status") in ("canceled", "expired", "rejected"):
                        if level.side == "buy":
                            self.risk.release_capital(level.price * level.amount)
                    del self.open_orders[order_id]

            logger.info("All grid orders processed (cancelled or reconciled)")
            self._persist()
