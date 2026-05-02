"""
RiskManager — dynamic capital deployment, inventory control, drawdown halt.

Key changes from v1:
  - No per-level stop-losses (conceptual conflict with grid mean-reversion)
  - Deployable capital is a dynamic function of equity, not a fixed cap
  - Inventory is a primary risk factor with asymmetric behaviour:
    when inventory > INVENTORY_WARN threshold, buy-side orders are blocked
  - Portfolio-level unwind: when drawdown halts the bot, the system flags
    that all positions should be flattened (grid.py handles the actual unwind)

capital_deployed = USDT committed to currently-open buy orders.
  Incremented by reserve_capital() when a buy order is placed.
  Decremented by release_capital() when a buy order fills or is cancelled.
"""
import json
import logging
import os
from collections import OrderedDict

import config as cfg

# Cap the retention of processed trade IDs so a long-running bot doesn't grow
# the risk_state.json file unbounded. The cap is comfortably larger than any
# reasonable fill velocity over a typical exchange reconciliation window.
_PROCESSED_TRADE_ID_LIMIT = 10_000

logger = logging.getLogger(__name__)


class RiskManager:
    def __init__(
        self,
        starting_equity: float,
        starting_inventory_btc: float = 0.0,
        starting_inventory_cost: float = 0.0,
        max_base_inventory: float | None = None,
    ):
        self.starting_equity = starting_equity
        self.peak_equity = starting_equity  # updated by mark_to_market()
        self.realized_pnl = 0.0
        self.capital_deployed = 0.0  # USDT in open buy orders
        self.inventory_btc = starting_inventory_btc
        self.inventory_cost = starting_inventory_cost
        # Per-pair inventory ceiling. cfg.MAX_BASE_INVENTORY is a single global
        # value, which is meaningless when running grids on assets with very
        # different USD ceilings (BTC vs ETH). Callers pass the per-pair cap;
        # if None (legacy / single-pair), the global is read lazily at use time.
        self._max_base_inventory_override: float | None = max_base_inventory
        self.halted = False
        self.unwind_requested = False
        self._last_mark_price: float = 0.0
        # Ordered by insertion so we can trim the oldest entries when the
        # bounded-retention cap is reached, and still get O(1) membership
        # tests via the underlying dict hash table.
        self._processed_trade_ids: OrderedDict[str, None] = OrderedDict()

    # ------------------------------------------------------------------
    # Capital reservation — called by grid when placing/cancelling orders
    # ------------------------------------------------------------------

    def reserve_capital(self, cost: float) -> None:
        """Called when a buy order is placed. Increments capital_deployed."""
        self.capital_deployed += cost

    def release_capital(self, cost: float) -> None:
        """Called when a buy order is cancelled or filled. Decrements capital_deployed."""
        self.capital_deployed = max(0.0, self.capital_deployed - cost)

    # ------------------------------------------------------------------
    # Mark-to-market
    # ------------------------------------------------------------------

    def mark_to_market(self, current_price: float) -> float:
        """
        Update peak_equity using current price for unrealized PnL on inventory.
        Returns current mark-to-market equity.
        Must be called from the poll loop before any risk decision.
        """
        self._last_mark_price = current_price
        equity = self.mtm_equity(current_price)
        self.peak_equity = max(self.peak_equity, equity)
        dd = self._drawdown_pct(equity)
        self._check_drawdown(dd)
        return equity

    def mtm_equity(self, current_price: float | None = None) -> float:
        """Mark-to-market equity = starting + realized + unrealized on inventory."""
        price = current_price if current_price is not None else self._last_mark_price
        unrealized = (self.inventory_btc * price) - self.inventory_cost if price > 0 else 0.0
        return self.starting_equity + self.realized_pnl + unrealized

    # ------------------------------------------------------------------
    # Deployable capital — dynamic, equity-driven
    # ------------------------------------------------------------------

    def deployable_capital(self) -> float:
        """
        How much USDT can be committed to open orders right now.
        Scales with equity and contracts during drawdowns.
        """
        equity = self.mtm_equity()
        if equity <= 0:
            return 0.0

        ratio = cfg.DEPLOY_RATIO

        if cfg.DRAWDOWN_DEPLOY_SCALE:
            drawdown_pct = self._drawdown_pct(equity)
            # linearly scale ratio down toward DEPLOY_RATIO_MIN as drawdown approaches MAX
            if drawdown_pct > 0 and cfg.MAX_DRAWDOWN_PCT > 0:
                contraction = drawdown_pct / cfg.MAX_DRAWDOWN_PCT
                contraction = min(1.0, contraction)
                ratio = cfg.DEPLOY_RATIO - contraction * (cfg.DEPLOY_RATIO - cfg.DEPLOY_RATIO_MIN)

        ratio = max(cfg.DEPLOY_RATIO_MIN, min(cfg.DEPLOY_RATIO_MAX, ratio))
        return equity * ratio

    # ------------------------------------------------------------------
    # Pre-order checks
    # ------------------------------------------------------------------

    def order_allowed(self, price: float, amount: float, side: str = "buy") -> bool:
        if self.halted:
            logger.error("Bot halted — no new orders")
            return False

        cost = price * amount
        if cost < cfg.MIN_ORDER_USDT:
            logger.warning("Order cost %.2f below MIN_ORDER_USDT (%.2f)", cost, cfg.MIN_ORDER_USDT)
            return False

        cap = self.deployable_capital()
        if self.capital_deployed + cost > cap:
            logger.warning(
                "Capital cap: %.2f + %.2f > %.2f deployable",
                self.capital_deployed, cost, cap,
            )
            return False

        if side == "buy" and self.inventory_btc + amount > self.effective_max_inventory():
            logger.warning(
                "Inventory limit: %.6f + %.6f > %.6f BTC (effective cap)",
                self.inventory_btc, amount, self.effective_max_inventory(),
            )
            return False

        return True

    def inventory_is_heavy(self) -> bool:
        """True when inventory exceeds the warning threshold — bias toward selling."""
        if self.inventory_btc <= 0:
            return False
        threshold = self.effective_max_inventory() * (cfg.INVENTORY_WARN_PCT / 100)
        return self.inventory_btc >= threshold

    # ------------------------------------------------------------------
    # Post-fill accounting
    # ------------------------------------------------------------------

    def record_fill(self, side: str, price: float, amount: float, trade_id: str | None = None) -> bool:
        """
        Record a fill. Returns True if the fill was new, False if already recorded.
        Idempotent when trade_id is provided.
        """
        if trade_id is not None:
            if trade_id in self._processed_trade_ids:
                return False
            self._processed_trade_ids[trade_id] = None
            while len(self._processed_trade_ids) > _PROCESSED_TRADE_ID_LIMIT:
                self._processed_trade_ids.popitem(last=False)

        cost = price * amount

        if side == "buy":
            # Capital was reserved when the order was placed; release it now.
            self.release_capital(cost)
            self.inventory_btc += amount
            self.inventory_cost += cost
        else:
            # Sells don't touch capital_deployed (sells don't reserve USDT capital)
            if self.inventory_btc > 0:
                avg_cost_per_btc = self.inventory_cost / self.inventory_btc
                # Cap cost_basis at the actual on-the-books inventory_cost.
                # If amount > inventory_btc (rounding, partial-fill-then-larger-
                # counter, manual exchange trades), the unbounded product would
                # subtract more cost than we ever had, understating realized PnL.
                cost_basis = min(avg_cost_per_btc * amount, self.inventory_cost)
                # Reduce inventory_cost proportionally BEFORE decrementing inventory_btc
                sold_fraction = min(amount / self.inventory_btc, 1.0)
                self.inventory_cost = max(0.0, self.inventory_cost * (1 - sold_fraction))
            else:
                cost_basis = cost  # no tracked inventory; treat as zero PnL
            self.realized_pnl += cost - cost_basis
            self.inventory_btc = max(0.0, self.inventory_btc - amount)

        # Mark-to-market drawdown check happens via mark_to_market(), not here.
        # But also do a snapshot check in case mark_to_market wasn't called recently.
        if self._last_mark_price > 0:
            equity = self.mtm_equity()
            self.peak_equity = max(self.peak_equity, equity)
            self._check_drawdown(self._drawdown_pct(equity))

        logger.info(
            "Fill | %s price=%.2f amt=%.6f | realized=%.2f | inv=%.6f BTC | dep=%.2f",
            side, price, amount, self.realized_pnl, self.inventory_btc, self.capital_deployed,
        )
        return True

    # ------------------------------------------------------------------
    # Dynamic order sizing
    # ------------------------------------------------------------------

    def current_order_size(self) -> float:
        if cfg.ORDER_SIZE_USDT > 0:
            return max(cfg.ORDER_SIZE_USDT, cfg.ORDER_SIZE_MIN_USDT)

        deployable = self.deployable_capital()
        if deployable <= 0:
            return cfg.ORDER_SIZE_MIN_USDT

        size = deployable * cfg.ORDER_SIZE_FRACTION
        size = max(cfg.ORDER_SIZE_MIN_USDT, min(cfg.ORDER_SIZE_MAX_USDT, size))
        return round(size, 2)

    # ------------------------------------------------------------------
    # Internal
    # ------------------------------------------------------------------

    def _drawdown_pct(self, equity: float | None = None) -> float:
        if equity is None:
            equity = self.mtm_equity()
        if self.peak_equity <= 0:
            return 0.0
        return (self.peak_equity - equity) / self.peak_equity * 100

    def _check_drawdown(self, dd_pct: float) -> None:
        if dd_pct >= cfg.MAX_DRAWDOWN_PCT:
            self.halted = True
            self.unwind_requested = True
            logger.error("DRAWDOWN HALT: %.2f%% >= %.2f%%", dd_pct, cfg.MAX_DRAWDOWN_PCT)

    # ------------------------------------------------------------------
    # State persistence — survives restarts
    # ------------------------------------------------------------------

    RISK_STATE_FILE = os.path.join("logs", "risk_state.json")

    def save_state(self) -> None:
        """Persist risk state so it survives restarts."""
        state = {
            "realized_pnl": self.realized_pnl,
            "inventory_btc": self.inventory_btc,
            "inventory_cost": self.inventory_cost,
            "peak_equity": self.peak_equity,
            "halted": self.halted,
            "unwind_requested": self.unwind_requested,
            "processed_trade_ids": list(self._processed_trade_ids.keys()),
        }
        tmp = self.RISK_STATE_FILE + ".tmp"
        os.makedirs(os.path.dirname(self.RISK_STATE_FILE), exist_ok=True)
        with open(tmp, "w") as f:
            json.dump(state, f, indent=2)
        os.replace(tmp, self.RISK_STATE_FILE)

    def load_state(self) -> bool:
        """Restore risk state from disk. Returns True if state was loaded."""
        if not os.path.exists(self.RISK_STATE_FILE):
            return False
        try:
            with open(self.RISK_STATE_FILE) as f:
                state = json.load(f)
            self.realized_pnl = state.get("realized_pnl", 0.0)
            self.inventory_btc = state.get("inventory_btc", 0.0)
            self.inventory_cost = state.get("inventory_cost", 0.0)
            self.peak_equity = state.get("peak_equity", self.starting_equity)
            self.halted = state.get("halted", False)
            self.unwind_requested = state.get("unwind_requested", False)
            # Restore processed trade IDs so post-restart reconciliation doesn't
            # double-record fills already accounted for in inventory/PnL.
            loaded_ids = state.get("processed_trade_ids", [])
            self._processed_trade_ids = OrderedDict(
                (tid, None) for tid in loaded_ids[-_PROCESSED_TRADE_ID_LIMIT:]
            )
            logger.info(
                "Risk state loaded: realized=%.2f inv=%.6f BTC cost=%.2f peak=%.2f",
                self.realized_pnl, self.inventory_btc, self.inventory_cost, self.peak_equity,
            )
            return True
        except Exception as exc:
            logger.error("Risk state load failed: %s — starting fresh", exc)
            return False

    # ------------------------------------------------------------------
    # Effective inventory cap
    # ------------------------------------------------------------------

    def effective_max_inventory(self) -> float:
        """
        Max BTC inventory = min(
            MAX_BASE_INVENTORY,                           # hard ceiling
            equity * MAX_INVENTORY_FRACTION / mark_price  # fraction of equity
        )

        Requires mark_to_market() to have been called first. Without a mark
        price the fraction-of-equity cap collapses to the hard ceiling, which
        on small accounts at high prices is far too permissive — so we refuse
        the computation rather than silently allow an oversized buy.
        """
        if self._last_mark_price <= 0:
            raise RuntimeError(
                "effective_max_inventory called before mark_to_market — "
                "this is a bug in caller ordering"
            )
        equity = self.mtm_equity()
        fraction_cap = equity * cfg.MAX_INVENTORY_FRACTION / self._last_mark_price
        return min(self.max_base_inventory, fraction_cap)

    @property
    def max_base_inventory(self) -> float:
        """The per-pair ceiling if set at construction; otherwise the live
        global config value (so tests that patch cfg still take effect)."""
        if self._max_base_inventory_override is not None:
            return self._max_base_inventory_override
        return cfg.MAX_BASE_INVENTORY

    def status(self) -> dict:
        equity = self.mtm_equity()
        return {
            "starting_equity": self.starting_equity,
            "equity": round(equity, 2),
            "mtm_equity": round(equity, 2),
            "mark_price": self._last_mark_price,
            "peak_equity": round(self.peak_equity, 2),
            "realized_pnl": round(self.realized_pnl, 2),
            "capital_deployed": round(self.capital_deployed, 2),
            "deployable_capital": round(self.deployable_capital(), 2),
            "inventory_btc": round(self.inventory_btc, 6),
            "inventory_cost": round(self.inventory_cost, 2),
            "inventory_heavy": self.inventory_is_heavy(),
            "drawdown_pct": round(self._drawdown_pct(equity), 2),
            "halted": self.halted,
            "unwind_requested": self.unwind_requested,
            "order_size_usdt": round(self.current_order_size(), 2),
            "order_size_mode": "fixed" if cfg.ORDER_SIZE_USDT > 0 else "fraction",
            "effective_max_inventory": round(self.effective_max_inventory(), 6),
        }
