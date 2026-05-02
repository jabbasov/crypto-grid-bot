"""
Entry point v2 — config validation, balance check, regime check,
grid placement with re-centering, log rotation.

Supports single-pair (default) and multi-pair modes.

CLI flags:
  --dry-run    Simulate orders without hitting the exchange
"""
import argparse
import logging
import logging.handlers
import os
import sys
import time

import config as cfg
from bot.exchange import Exchange
from bot.grid import GridBot
from bot.notify import Notifier, add_json_log_handler
from bot.portfolio import PortfolioAllocator
from bot.regime import RegimeDetector
from bot.risk import RiskManager
from bot.health import write_health
from bot.unwind import InventoryUnwinder

LOG_DIR = "logs"
os.makedirs(LOG_DIR, exist_ok=True)

# Rotating file handler — prevents unbounded log growth
_file_handler = logging.handlers.RotatingFileHandler(
    os.path.join(LOG_DIR, "bot.log"),
    maxBytes=cfg.LOG_MAX_BYTES,
    backupCount=cfg.LOG_BACKUP_COUNT,
)
_file_handler.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] %(name)s — %(message)s"))

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s — %(message)s",
    handlers=[logging.StreamHandler(), _file_handler],
)
add_json_log_handler(LOG_DIR)
logger = logging.getLogger(__name__)


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Crypto Grid Bot v2")
    parser.add_argument(
        "--dry-run", action="store_true", default=cfg.DRY_RUN,
        help="Simulate orders without sending to exchange",
    )
    return parser.parse_args()


# ------------------------------------------------------------------
# Per-pair context — holds bot, risk, regime state for one symbol
# ------------------------------------------------------------------

class PairContext:
    """Encapsulates the grid bot, risk manager, and regime state for one pair."""

    def __init__(
        self,
        symbol: str,
        exchange: Exchange,
        starting_equity: float,
        starting_inventory_btc: float = 0.0,
        starting_inventory_cost: float = 0.0,
        max_base_inventory: float | None = None,
    ):
        self.symbol = symbol
        self.exchange = exchange

        self.detector = RegimeDetector(
            vol_window=cfg.VOL_WINDOW,
            vol_kill_threshold=cfg.VOL_KILL_THRESHOLD,
            vol_resume_threshold=getattr(cfg, "VOL_RESUME_THRESHOLD", None),
            trend_ma_fast=cfg.TREND_MA_FAST,
            trend_ma_slow=cfg.TREND_MA_SLOW,
            trend_strength_reject_pct=getattr(
                cfg, "TREND_STRENGTH_REJECT_PCT", cfg.TREND_STRENGTH_PCT,
            ),
            trend_strength_accept_pct=getattr(
                cfg, "TREND_STRENGTH_ACCEPT_PCT", None,
            ),
        )
        self.risk = RiskManager(
            starting_equity,
            starting_inventory_btc=starting_inventory_btc,
            starting_inventory_cost=starting_inventory_cost,
            max_base_inventory=max_base_inventory,
        )
        self.bot = GridBot(exchange, self.risk, regime=self.detector)

        self.allowed = False
        self.regime_result: dict = {}
        self.realized_vol: float | None = None
        self._prev_allowed: bool | None = None
        self._prev_inventory_heavy: bool = False
        self.recenter_count: int = 0
        self.reconciliation_summary: dict | None = None

    def check_regime(self) -> tuple[bool, bool]:
        """Returns (currently_allowed, transitioned_to_allowed)."""
        prev = self._prev_allowed
        self.allowed, self.regime_result = self.bot.regime_allows_trading()
        self.realized_vol = self.regime_result.get("realized_vol")
        transitioned = (prev is False and self.allowed)
        self._prev_allowed = self.allowed
        return self.allowed, transitioned

    def init_grid(self) -> None:
        """Load state or build fresh grid."""
        if self.bot.load_state():
            logger.info("[%s] Resumed from saved state", self.symbol)
            self.reconciliation_summary = self.bot.reconcile_on_startup()
        elif self.allowed:
            mid_price = self.exchange.get_price(self.symbol)
            logger.info("[%s] Mid price: %.2f | Deployable: %.2f USDT",
                        self.symbol, mid_price, self.risk.deployable_capital())
            self.bot.build_grid(mid_price, realized_vol=self.realized_vol)
            self.bot.place_grid()
        else:
            logger.info("[%s] Standing by — regime not suitable", self.symbol)


def main() -> None:
    args = parse_args()
    dry_run: bool = args.dry_run

    # 1. Validate config — fail fast
    try:
        cfg.validate()
    except ValueError as exc:
        logger.error("Config invalid:\n%s", exc)
        raise SystemExit(1)

    symbols = cfg.SYMBOLS if len(cfg.SYMBOLS) > 0 else [cfg.SYMBOL]
    multi_pair = len(symbols) > 1

    logger.info(
        "Starting grid bot v2%s | pairs=%s",
        " [DRY-RUN]" if dry_run else "", symbols,
    )
    logger.info(
        "Fee model: RT cost=%.3f%% | min spacing=%.3f%% | configured spacing=%.3f%%",
        cfg.round_trip_cost_pct(), cfg.min_viable_spacing_pct(), cfg.GRID_SPACING_PCT,
    )

    # 2. Connect exchange
    exchange = Exchange(dry_run=dry_run)
    notifier = Notifier()

    # 3. Balance validation — per-pair balances from a single fetch.
    per_pair_balances = exchange.validate_balances(symbols)
    usdt_balance = per_pair_balances[symbols[0]]["usdt"]
    pair_prices = {sym: exchange.get_price(sym) for sym in symbols}
    current_price = pair_prices[symbols[0]]

    starting_equity = usdt_balance

    logger.info(
        "Account state: %.2f USDT | starting_equity=%.2f USDT | prices=%s",
        usdt_balance, starting_equity, pair_prices,
    )
    for sym in symbols:
        b = per_pair_balances[sym]
        logger.info(
            "[%s] Starting inventory: %.6f %s (@ %.2f)",
            sym, b["base"], b["base_asset"], pair_prices[sym],
        )

    if starting_equity < cfg.MIN_ORDER_USDT:
        logger.error("Insufficient equity (%.2f < %.2f)", starting_equity, cfg.MIN_ORDER_USDT)
        raise SystemExit(1)

    # Dynamic config validation with live numbers. The btc_price arg is only
    # meaningful when BTC/USDT is one of the running symbols — otherwise it
    # would validate the BTC inventory cap against the wrong asset's price.
    if "BTC/USDT" in symbols:
        cfg.validate(starting_equity=starting_equity, btc_price=pair_prices["BTC/USDT"])
    else:
        cfg.validate(starting_equity=starting_equity)

    # 4. Portfolio allocation (multi-pair) or direct (single-pair)
    allocator = None
    if multi_pair:
        allocator = PortfolioAllocator(symbols, exchange)
        allocations = allocator.compute_allocations(starting_equity)
        logger.info("Multi-pair allocations: %s", allocations)
    else:
        allocations = {symbols[0]: starting_equity}

    # 5. Create per-pair contexts
    pairs: dict[str, PairContext] = {}
    for sym in symbols:
        pair_equity = allocations.get(sym, starting_equity / len(symbols))
        pair_price = pair_prices[sym]
        pair_base = per_pair_balances[sym]["base"]

        # Cold-start cost basis: the user's true basis for any pre-existing
        # inventory is unknown. Marking it at the current price gives zero
        # unrealized PnL — the correct neutral assumption that keeps peak_equity
        # honest at startup (a zero cost basis would inflate peak_equity by the
        # entire mark value, mis-calibrating the drawdown halt from minute one).
        # Trade-off: realized PnL on the *first* sells of pre-existing inventory
        # will be reported as zero rather than against the unknown true basis.
        # Persisted risk_state.json, when present, overrides this via load_state.
        initial_cost = pair_base * pair_price if pair_base > 0 else 0.0
        if pair_base > 0:
            logger.warning(
                "[%s] cold start with %.6f %s inventory — marking at current "
                "price %.2f for cost-basis purposes. Realized PnL on the FIRST "
                "sells of this pre-existing inventory will be reported as zero "
                "(unknown true basis). Import exchange trade history or start "
                "flat to track true PnL.",
                sym, pair_base, per_pair_balances[sym]["base_asset"], pair_price,
            )

        pair_max_inventory = cfg.PAIR_OVERRIDES.get(sym, {}).get(
            "MAX_BASE_INVENTORY", cfg.MAX_BASE_INVENTORY,
        )
        ctx = PairContext(
            sym, exchange, pair_equity,
            starting_inventory_btc=pair_base,
            starting_inventory_cost=initial_cost,
            max_base_inventory=pair_max_inventory,
        )
        # Mark-to-market before loading state
        ctx.risk.mark_to_market(pair_price)
        # Load persisted risk state (overrides starting inventory with tracked state)
        state_loaded = ctx.risk.load_state()
        ctx.risk.mark_to_market(pair_price)

        if pair_base > 0 and not state_loaded:
            notifier.cold_start_inventory(sym, pair_base, per_pair_balances[sym]["base_asset"])

        ctx.check_regime()

        if not ctx.allowed:
            reason = ctx.regime_result.get("reason", "unknown")
            logger.warning("[%s] Regime blocked: %s", sym, reason)
            notifier.regime_blocked(f"[{sym}] {reason}")
        else:
            logger.info("[%s] Regime OK: %s", sym, ctx.regime_result)

        ctx.init_grid()
        pairs[sym] = ctx

    # 5b. Wire on_fill callback for WebSocket fills (idempotent via trade_id)
    def _on_websocket_fill(order: dict) -> None:
        """Called from WebSocket thread. Dispatches to the owning pair's bot
        under its lock so poll-loop sync_fills and WS fills can't race."""
        order_id = str(order.get("id", ""))
        for ctx in pairs.values():
            if order_id in ctx.bot.open_orders:
                ctx.bot.handle_external_fill(order)
                return

    exchange.on_fill = _on_websocket_fill

    # 5c. Start WebSocket fill listener (supplements polling)
    ws_listener = None
    if cfg.USE_WEBSOCKET_FILLS and not dry_run:
        from bot.websocket import FillListener
        api_key = os.getenv("BINANCE_API_KEY", "")
        testnet = os.getenv("BINANCE_TESTNET", "true").lower() == "true"
        if api_key:
            ws_listener = FillListener(
                api_key=api_key,
                on_fill=exchange._fire_on_fill,
                testnet=testnet,
                on_disconnect=notifier.websocket_disconnected,
                on_reconnect=notifier.websocket_reconnected,
            )
            ws_listener.start()
        else:
            logger.warning("WebSocket fills enabled but no API key — skipping")

    # 5d. Per-pair reconciliation summary + aggregated startup status
    for sym, ctx in pairs.items():
        if ctx.reconciliation_summary:
            notifier.reconciliation_summary(sym, ctx.reconciliation_summary)

    notifier.startup_status(
        dry_run=dry_run,
        symbols=symbols,
        starting_equity=starting_equity,
        pair_prices=pair_prices,
        deployable={sym: ctx.risk.deployable_capital() for sym, ctx in pairs.items()},
        regime={sym: ctx.regime_result for sym, ctx in pairs.items()},
        open_orders={sym: len(ctx.bot.open_orders) for sym, ctx in pairs.items()},
        grid_mids={sym: ctx.bot._grid_mid_price for sym, ctx in pairs.items()},
        inventory={sym: ctx.risk.inventory_btc for sym, ctx in pairs.items()},
    )

    logger.info(
        "Bot live | dry_run=%s | pairs=%d | poll=%ds | ws=%s | Ctrl+C to stop",
        dry_run, len(pairs), cfg.POLL_INTERVAL,
        "on" if ws_listener and ws_listener.is_running else "off",
    )

    last_regime_check = time.time()
    last_summary_time = time.time()
    last_regime_results: dict[str, dict] = {
        sym: ctx.regime_result for sym, ctx in pairs.items()
    }

    # 6. Poll loop
    shutdown_reason = "unknown"
    any_halted = False
    was_circuit_open = False
    try:
        while True:
            # Check if any pair's risk is halted
            any_halted = any(ctx.risk.halted for ctx in pairs.values())
            if any_halted:
                shutdown_reason = "drawdown_halt"
                break

            time.sleep(cfg.POLL_INTERVAL)

            for sym, ctx in pairs.items():
                # Sync fills
                try:
                    ctx.bot.sync_fills()
                except RuntimeError as exc:
                    logger.error("[%s] Circuit breaker: %s", sym, exc)
                    notifier.circuit_breaker_open()
                    was_circuit_open = True
                    continue
                except Exception as exc:
                    logger.error("[%s] sync_fills error: %s", sym, exc)
                    continue

                # Mark-to-market + re-centering check + inventory crossover
                try:
                    current_price = exchange.get_price(sym)
                    ctx.risk.mark_to_market(current_price)

                    is_heavy = ctx.risk.inventory_is_heavy()
                    if is_heavy and not ctx._prev_inventory_heavy:
                        notifier.inventory_heavy(
                            sym, ctx.risk.inventory_btc, ctx.risk.effective_max_inventory(),
                        )
                    elif not is_heavy and ctx._prev_inventory_heavy:
                        notifier.inventory_normal(sym, ctx.risk.inventory_btc)
                    ctx._prev_inventory_heavy = is_heavy

                    if ctx.bot.needs_recenter(current_price):
                        ctx.recenter_count += 1
                        ctx.bot.recenter(current_price, realized_vol=ctx.realized_vol)
                except Exception as exc:
                    logger.error("[%s] Recenter/MTM error: %s", sym, exc)

                status = ctx.risk.status()
                logger.info("[%s] Risk: %s", sym, status)

            # Circuit breaker recovery detection
            is_open_now = exchange.circuit_breaker.is_open
            if was_circuit_open and not is_open_now:
                notifier.circuit_breaker_closed()
            was_circuit_open = is_open_now

            # Health status file (aggregate)
            agg_risk = {sym: ctx.risk.status() for sym, ctx in pairs.items()}
            agg_orders = sum(len(ctx.bot.open_orders) for ctx in pairs.values())
            write_health({
                "running": True,
                "dry_run": dry_run,
                "symbols": symbols,
                "open_orders": agg_orders,
                "risk": agg_risk if multi_pair else next(iter(agg_risk.values())),
                "rate_limit_remaining": exchange.rate_limiter.remaining(),
                "regime": last_regime_results if multi_pair else next(iter(last_regime_results.values())),
                "portfolio": allocator.status() if allocator else None,
            })

            # Periodic summary (6h default)
            if time.time() - last_summary_time >= cfg.SUMMARY_INTERVAL_SECONDS:
                primary = next(iter(pairs.values()))
                total_recenters = sum(ctx.recenter_count for ctx in pairs.values())
                notifier.periodic_summary(primary.risk.status(), agg_orders, total_recenters)
                for ctx in pairs.values():
                    ctx.recenter_count = 0
                last_summary_time = time.time()

            # Periodic regime re-check + config hot-reload
            if time.time() - last_regime_check >= cfg.REGIME_CHECK_INTERVAL:
                updated_keys = cfg.apply_overrides()
                if updated_keys:
                    logger.info("Config hot-reloaded: %s", updated_keys)

                # Recompute portfolio allocations if multi-pair.
                # mtm_equity = starting_equity_slice + realized + unrealized;
                # summing slices reproduces the original total. Each ctx has
                # been mark_to_market'd in the per-pair loop above, so
                # _last_mark_price is current.
                if allocator:
                    total_equity = sum(
                        ctx.risk.mtm_equity() for ctx in pairs.values()
                    )
                    allocator.compute_allocations(total_equity)

                for sym, ctx in pairs.items():
                    _, transitioned_to_allowed = ctx.check_regime()
                    last_regime_results[sym] = ctx.regime_result
                    last_regime_check = time.time()

                    if not ctx.allowed:
                        reason = ctx.regime_result.get("reason", "unknown")
                        logger.warning("[%s] Regime shifted: %s", sym, reason)
                        notifier.regime_blocked(f"[{sym}] {reason}")
                    else:
                        if transitioned_to_allowed:
                            notifier.regime_resumed(sym, ctx.regime_result)
                        logger.info("[%s] Regime re-check OK", sym)
                        if not ctx.bot.open_orders and not ctx.bot.levels:
                            mid_price = exchange.get_price(sym)
                            logger.info("[%s] Regime now allows — building grid at %.2f", sym, mid_price)
                            ctx.bot.build_grid(mid_price, realized_vol=ctx.realized_vol)
                            ctx.bot.place_grid()

    except KeyboardInterrupt:
        logger.info("Shutdown requested")
        shutdown_reason = "keyboard_interrupt"
    except Exception as exc:
        logger.exception("Unhandled exception in poll loop")
        shutdown_reason = f"exception: {type(exc).__name__}: {exc}"
    else:
        shutdown_reason = "drawdown_halt" if any_halted else "unknown"
    finally:
        for sym, ctx in pairs.items():
            if ctx.risk.halted:
                notifier.drawdown_halt(ctx.risk.status()["drawdown_pct"])
                if ctx.risk.unwind_requested:
                    logger.warning("[%s] Drawdown halt — unwinding", sym)
                    notifier.inventory_unwind(ctx.risk.inventory_btc)
                    unwinder = InventoryUnwinder(
                        exchange, ctx.risk, notifier, ledger=ctx.bot.ledger,
                    )
                    unwind_ok = unwinder.unwind(sym)
                    logger.info("[%s] Unwind result: %s", sym, "success" if unwind_ok else "FAILED")
            try:
                ctx.bot.cancel_all()
            except Exception as exc:
                logger.error("[%s] cancel_all failed on shutdown: %s", sym, exc)
            try:
                ctx.risk.save_state()
            except Exception as exc:
                logger.error("[%s] risk.save_state failed on shutdown: %s", sym, exc)
            logger.info("[%s] Final: %s", sym, ctx.risk.status())

        try:
            agg_risk = {sym: ctx.risk.status() for sym, ctx in pairs.items()}
            notifier.shutdown(shutdown_reason, agg_risk)
        except Exception as exc:
            logger.error("Shutdown notification failed: %s", exc)
            agg_risk = {sym: ctx.risk.status() for sym, ctx in pairs.items()}

        if ws_listener:
            ws_listener.stop()
        notifier.close()

        write_health({
            "running": False,
            "shutdown_reason": shutdown_reason,
            "dry_run": dry_run,
            "symbols": symbols,
            "open_orders": 0,
            "risk": agg_risk if multi_pair else next(iter(agg_risk.values())),
        })

    sys.exit(0)


if __name__ == "__main__":
    main()
