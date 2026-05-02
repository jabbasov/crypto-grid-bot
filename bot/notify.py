"""
Structured logging and optional Telegram notifications.
v2: removed stop_loss_fired, added grid_recentered and inventory_unwind.
Telegram posts are non-blocking via ThreadPoolExecutor.
"""
import json
import logging
import os
import threading
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone

logger = logging.getLogger(__name__)


class JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        payload = {
            "ts": datetime.fromtimestamp(record.created, tz=timezone.utc).isoformat(),
            "level": record.levelname,
            "logger": record.name,
            "msg": record.getMessage(),
        }
        if record.exc_info:
            payload["exc"] = self.formatException(record.exc_info)
        return json.dumps(payload)


def add_json_log_handler(log_dir: str = "logs") -> None:
    os.makedirs(log_dir, exist_ok=True)
    handler = logging.FileHandler(os.path.join(log_dir, "bot_structured.jsonl"))
    handler.setFormatter(JsonFormatter())
    logging.getLogger().addHandler(handler)


class Notifier:
    # Cap the in-flight Telegram queue. ThreadPoolExecutor itself is
    # unbounded, so if Telegram is slow / down and notifications fire faster
    # than they drain (fast market with many fills), the internal queue grows
    # without bound. We track pending count manually and drop with a warning
    # past the cap — preferable to a memory blow-up, and the dropped messages
    # are still recorded in the local log via logger.info above.
    _MAX_PENDING = 64

    def __init__(self):
        self._token = os.getenv("TELEGRAM_TOKEN", "").strip()
        self._chat_id = os.getenv("TELEGRAM_CHAT_ID", "").strip()
        self._enabled = bool(self._token and self._chat_id)
        self._executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="notify")
        self._pending = 0
        self._pending_lock = threading.Lock()
        if self._enabled:
            logger.info("Telegram notifications enabled (chat_id=%s)", self._chat_id)

    def send(self, message: str) -> None:
        logger.info("[NOTIFY] %s", message)
        if not self._enabled:
            return
        with self._pending_lock:
            if self._pending >= self._MAX_PENDING:
                logger.warning(
                    "Telegram queue full (%d pending) — dropping message",
                    self._pending,
                )
                return
            self._pending += 1
        self._executor.submit(self._post_and_count, message)

    def _post_and_count(self, message: str) -> None:
        try:
            self._post_blocking(message)
        finally:
            with self._pending_lock:
                self._pending -= 1

    def periodic_summary(
        self,
        risk_status: dict,
        open_order_count: int,
        recenter_count: int = 0,
    ) -> None:
        lines = [
            "6h Summary",
            f"MTM Equity: {risk_status.get('mtm_equity', 0):.2f} USDT",
            f"Mark Price: {risk_status.get('mark_price', 0):.2f}",
            f"Realized PnL: {risk_status.get('realized_pnl', 0):+.2f} USDT",
            f"Drawdown: {risk_status.get('drawdown_pct', 0):.2f}%",
            f"Deployed: {risk_status.get('capital_deployed', 0):.2f} / "
            f"{risk_status.get('deployable_capital', 0):.2f} USDT",
            f"Inventory: {risk_status.get('inventory_btc', 0):.6f} BTC"
            f" {'[HEAVY]' if risk_status.get('inventory_heavy') else ''}",
            f"Open orders: {open_order_count}",
            f"Recenters: {recenter_count}",
            f"Halted: {risk_status.get('halted', False)}",
        ]
        self.send("\n".join(lines))

    def startup_status(
        self,
        *,
        dry_run: bool,
        symbols: list[str],
        starting_equity: float,
        pair_prices: dict[str, float],
        deployable: dict[str, float],
        regime: dict[str, dict],
        open_orders: dict[str, int],
        grid_mids: dict[str, float],
        inventory: dict[str, float],
    ) -> None:
        lines = [
            f"Bot started{' [DRY-RUN]' if dry_run else ''}",
            f"Pairs: {', '.join(symbols)}",
            f"Equity: {starting_equity:.2f} USDT",
            "",
        ]
        for sym in symbols:
            r = regime.get(sym, {})
            regime_status = "OK" if r.get("trade_allowed") else f"BLOCKED ({r.get('reason', 'unknown')})"
            lines += [
                f"[{sym}]",
                f"  Price: {pair_prices.get(sym, 0):.2f}",
                f"  Mid: {grid_mids.get(sym, 0):.2f}",
                f"  Deployable: {deployable.get(sym, 0):.2f} USDT",
                f"  Inventory: {inventory.get(sym, 0):.6f}",
                f"  Open orders: {open_orders.get(sym, 0)}",
                f"  Regime: {regime_status}",
                "",
            ]
        self.send("\n".join(lines).rstrip())

    def shutdown(self, reason: str, agg_risk: dict) -> None:
        lines = [f"Bot stopped: {reason}"]
        for sym, status in agg_risk.items():
            lines.append(
                f"[{sym}] equity={status.get('mtm_equity', 0):.2f} "
                f"realized={status.get('realized_pnl', 0):+.2f} "
                f"inv={status.get('inventory_btc', 0):.6f}"
            )
        self.send("\n".join(lines))

    def regime_blocked(self, reason: str) -> None:
        self.send(f"Regime block: {reason}")

    def regime_resumed(self, symbol: str, regime: dict) -> None:
        rv = regime.get("realized_vol", 0) or 0
        ts = regime.get("trend_pct", 0) or 0
        self.send(f"[{symbol}] Regime cleared — trading resumed (vol={rv:.1%}, trend={ts:.2f}%)")

    def drawdown_halt(self, drawdown_pct: float) -> None:
        self.send(f"Drawdown halt at {drawdown_pct:.2f}%")

    def vol_kill(self, realized_vol: float) -> None:
        self.send(f"Vol kill: realized vol = {realized_vol:.1%}")

    def grid_recentered(self, old_mid: float, new_mid: float) -> None:
        self.send(f"Grid re-centered: {old_mid:.2f} -> {new_mid:.2f}")

    def inventory_unwind(self, inventory_btc: float) -> None:
        self.send(f"Inventory unwind requested: {inventory_btc:.6f} BTC")

    def inventory_heavy(self, symbol: str, inventory: float, max_inventory: float) -> None:
        pct = (inventory / max_inventory * 100) if max_inventory > 0 else 0
        self.send(
            f"[{symbol}] Inventory heavy: {inventory:.6f} BTC ({pct:.0f}% of cap) — "
            f"buy-side throttled until reduced"
        )

    def inventory_normal(self, symbol: str, inventory: float) -> None:
        self.send(f"[{symbol}] Inventory back to normal: {inventory:.6f} BTC — buys re-enabled")

    def circuit_breaker_open(self) -> None:
        self.send("Circuit breaker OPEN — exchange calls halted")

    def circuit_breaker_closed(self) -> None:
        self.send("Circuit breaker recovered — exchange calls resumed")

    def reconciliation_summary(self, symbol: str, summary: dict) -> None:
        if not any(summary.get(k, 0) for k in ("fills_recorded", "orphans_cancelled", "removed")):
            return
        self.send(
            f"[{symbol}] Reconciliation: "
            f"{summary.get('fills_recorded', 0)} fills, "
            f"{summary.get('orphans_cancelled', 0)} orphans cancelled, "
            f"{summary.get('removed', 0)} removed | "
            f"{summary.get('open_orders_after', 0)} orders active"
        )

    def cold_start_inventory(self, symbol: str, amount: float, asset: str) -> None:
        self.send(
            f"[{symbol}] Cold start with {amount:.6f} {asset} inventory and unknown cost basis. "
            f"Realized PnL will exclude gains/losses on starting inventory until you import "
            f"cost basis from exchange trade history."
        )

    def websocket_disconnected(self, reason: str) -> None:
        self.send(f"WebSocket disconnected ({reason}) — falling back to polling, will reconnect")

    def websocket_reconnected(self) -> None:
        self.send("WebSocket reconnected — real-time fills resumed")

    def close(self) -> None:
        """Shut down the notification thread pool."""
        self._executor.shutdown(wait=False)

    def _post_blocking(self, text: str) -> None:
        url = f"https://api.telegram.org/bot{self._token}/sendMessage"
        payload = json.dumps({
            "chat_id": self._chat_id, "text": text, "parse_mode": "Markdown",
        }).encode()
        req = urllib.request.Request(
            url, data=payload,
            headers={"Content-Type": "application/json"}, method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=5) as resp:
                if resp.status != 200:
                    logger.warning("Telegram HTTP %d", resp.status)
        except Exception as exc:
            logger.warning("Telegram failed: %s", exc)
