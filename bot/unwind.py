"""
Inventory unwind — sell all held BTC when a drawdown halt is triggered.

Places a limit order slightly below bid to protect against runaway fills,
then polls until filled or timeout. Fills are routed through the ExecutionLedger
so repeated partial-fill snapshots can't double-book realized PnL.
"""
import logging
import time

import config as cfg
from bot.ledger import ExecutionLedger

logger = logging.getLogger(__name__)


class InventoryUnwinder:
    def __init__(self, exchange, risk, notifier, ledger: ExecutionLedger | None = None):
        self.exchange = exchange
        self.risk = risk
        self.notifier = notifier
        # Share the main grid's ledger when available so idempotency keys are
        # consistent across sync_fills and the unwinder. A fresh ledger is
        # acceptable when unwind runs standalone (e.g. first cold-start halt).
        self.ledger = ledger or ExecutionLedger()

    def _apply_status(self, status: dict) -> None:
        """Record any new fill information on `status` via the ledger, then
        feed each newly-recorded trade into risk with its trade_id so the
        accounting is idempotent across repeated snapshots."""
        price_lookup = getattr(self.exchange, "get_price_cached", None)
        new_trades = self.ledger.record_from_exchange(status, price_lookup=price_lookup)
        for trade in new_trades:
            self.risk.record_fill(
                trade.side, trade.price, trade.amount, trade_id=trade.trade_id,
            )

    def unwind(self, symbol: str) -> bool:
        """
        Sell all BTC inventory using a best-effort limit order.
        Returns True if unwind completed successfully, False otherwise.
        """
        btc_amount = self.exchange.get_balance("BTC")
        if btc_amount <= 0:
            logger.info("Unwind: no BTC inventory to sell")
            return True

        bid, ask = self.exchange.get_bid_ask(symbol)

        # Check if the bid-ask spread itself is too wide
        if ask > 0 and bid > 0:
            spread_pct = (ask - bid) / ask * 100
            if spread_pct > cfg.UNWIND_MAX_SLIPPAGE_PCT:
                logger.error(
                    "Unwind aborted — spread too wide (%.2f%% > %.2f%%), "
                    "bid=%.2f, ask=%.2f",
                    spread_pct, cfg.UNWIND_MAX_SLIPPAGE_PCT, bid, ask,
                )
                return False

        unwind_price = round(bid * (1 - cfg.UNWIND_MAX_SLIPPAGE_PCT / 100), 2)

        logger.info(
            "Unwind: selling %.6f BTC @ %.2f (bid=%.2f, slip=%.2f%%)",
            btc_amount, unwind_price, bid, cfg.UNWIND_MAX_SLIPPAGE_PCT,
        )

        order = self.exchange.place_limit_order("sell", btc_amount, unwind_price, symbol)
        order_id = order["id"]

        deadline = time.time() + cfg.UNWIND_TIMEOUT_SECONDS
        while time.time() < deadline:
            time.sleep(5)
            status = self.exchange.fetch_order(order_id, symbol)
            self._apply_status(status)

            if status.get("status") == "closed":
                filled_amount = float(status.get("filled") or btc_amount)
                filled_price = float(status.get("average") or unwind_price)
                self.notifier.send(
                    f"Inventory unwind completed: sold {filled_amount:.6f} BTC @ {filled_price:.2f}"
                )
                logger.info("Unwind completed successfully")
                return True

            current_filled = float(status.get("filled") or 0)
            if current_filled > 0:
                logger.info(
                    "Unwind partial: %.6f / %.6f BTC filled so far",
                    current_filled, btc_amount,
                )

        # Timeout — fetch final state, record any remaining partial fill, then cancel
        try:
            final_status = self.exchange.fetch_order(order_id, symbol)
            self._apply_status(final_status)
            partial_filled = float(final_status.get("filled") or 0)
            if partial_filled > 0:
                partial_price = float(final_status.get("average") or unwind_price)
                self.notifier.send(
                    f"Inventory unwind PARTIAL: sold {partial_filled:.6f} BTC @ {partial_price:.2f} "
                    f"of {btc_amount:.6f} requested"
                )
            self.exchange.cancel_order(order_id, symbol)
        except Exception as exc:
            logger.warning("Could not fetch/cancel unwind order %s: %s", order_id, exc)

        logger.error("Inventory unwind FAILED — timed out after %ds", cfg.UNWIND_TIMEOUT_SECONDS)
        self.notifier.send("Inventory unwind FAILED — manual intervention required")
        return False
