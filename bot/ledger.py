"""
Execution ledger — single source of truth for confirmed fills.

Every state transition in the grid bot (counter order placement, stop-loss
linkage, risk accounting) must be driven by confirmed executions recorded
here, never by inferred order disappearance.

Flow:
  1. Exchange returns a trade via fetch_order / fetch_my_trades
  2. Caller constructs a TradeRecord and calls ledger.record()
  3. grid.py queries ledger.is_fully_filled(order_id) before acting
  4. risk.py is updated only after the ledger confirms a fill
"""
import logging
from dataclasses import dataclass, field
from typing import Callable, Optional

logger = logging.getLogger(__name__)


@dataclass
class TradeRecord:
    order_id: str
    trade_id: str       # exchange trade ID (unique per partial fill)
    side: str           # "buy" | "sell"
    price: float        # average execution price
    amount: float       # BTC quantity executed in this trade
    cost: float         # USDT = price * amount (before fees)
    fee_usdt: float     # exchange fee in USDT
    timestamp_ms: int   # exchange timestamp in milliseconds


@dataclass
class OrderFillSummary:
    order_id: str
    side: str
    total_amount: float   # BTC filled
    total_cost: float     # USDT gross
    total_fees: float     # USDT
    avg_price: float
    trade_count: int


class ExecutionLedger:
    """
    Tracks confirmed fills from exchange trade history.
    Supports partial fills — an order may fill across multiple trades.
    """

    def __init__(self):
        self._trades: dict[str, TradeRecord] = {}         # trade_id → TradeRecord
        self._order_trades: dict[str, list[str]] = {}     # order_id → [trade_ids]
        # Cumulative BTC recorded per order across BOTH the trades-list and the
        # synthetic paths. Updated in record() whenever a trade is newly
        # inserted, so the synthetic path can compute increments against the
        # true total — not just what the synthetic path itself has seen.
        # (Earlier per-path bookkeeping double-counted when a trades-list fill
        # arrived first and a later snapshot then took the synthetic path.)
        self._recorded_amount: dict[str, float] = {}

    # ------------------------------------------------------------------
    # Fee normalisation
    # ------------------------------------------------------------------

    @staticmethod
    def _fee_to_usdt(
        fee_info: dict,
        price_lookup: Optional[Callable[[str], float]] = None,
    ) -> float:
        currency = (fee_info.get("currency") or "").upper()
        cost = float(fee_info.get("cost") or 0)
        if cost == 0:
            return 0.0
        if currency in ("USDT", "BUSD", "USD"):
            return cost
        if price_lookup is None:
            logger.warning(
                "Fee in %s (%.6f) recorded as 0 — no price_lookup provided",
                currency or "?", cost,
            )
            return 0.0
        try:
            px = float(price_lookup(f"{currency}/USDT"))
        except Exception as exc:
            logger.warning(
                "Fee conversion %s→USDT failed (%s) — recorded as 0", currency, exc,
            )
            return 0.0
        if px <= 0:
            logger.warning("Fee conversion %s→USDT got non-positive price", currency)
            return 0.0
        return cost * px

    # ------------------------------------------------------------------
    # Recording
    # ------------------------------------------------------------------

    def record(self, trade: TradeRecord) -> bool:
        """
        Record a confirmed trade. Returns True if the trade was new.
        Idempotent — recording the same trade_id twice is a no-op.
        """
        if trade.trade_id in self._trades:
            return False

        self._trades[trade.trade_id] = trade
        self._order_trades.setdefault(trade.order_id, []).append(trade.trade_id)
        self._recorded_amount[trade.order_id] = (
            self._recorded_amount.get(trade.order_id, 0.0) + trade.amount
        )

        logger.info(
            "Ledger | %s trade_id=%s order_id=%s price=%.2f amount=%.6f "
            "cost=%.4f fee=%.4f",
            trade.side, trade.trade_id, trade.order_id,
            trade.price, trade.amount, trade.cost, trade.fee_usdt,
        )
        return True

    def record_from_exchange(
        self,
        order: dict,
        price_lookup: Optional[Callable[[str], float]] = None,
    ) -> list[TradeRecord]:
        """
        Parse a ccxt order dict (with embedded trades or fill data) and record
        all fills. Returns the list of new TradeRecord objects recorded.

        Handles both:
          - orders with order["trades"] list (Binance spot fills)
          - orders where filled amount is set but no trades list (partial info)

        `price_lookup(symbol)` — optional callable used to convert fees quoted
        in a non-USDT asset (typically BNB, when the BNB fee discount is on)
        into USDT. If the lookup fails, the fee is recorded as zero and a
        warning is logged — the fill itself is still recorded.
        """
        new_records: list[TradeRecord] = []
        order_id = str(order["id"])
        side = order["side"]

        trades = order.get("trades") or []

        if trades:
            for t in trades:
                fee = 0.0
                if t.get("fee"):
                    fee = self._fee_to_usdt(t["fee"], price_lookup)

                rec = TradeRecord(
                    order_id=order_id,
                    trade_id=str(t.get("id", f"{order_id}_0")),
                    side=side,
                    price=float(t["price"]),
                    amount=float(t["amount"]),
                    cost=float(t.get("cost", t["price"] * t["amount"])),
                    fee_usdt=fee,
                    timestamp_ms=int(t.get("timestamp") or order.get("timestamp") or 0),
                )
                if self.record(rec):
                    new_records.append(rec)
        elif float(order.get("filled", 0)) > 0:
            # No individual trade records — synthesise one per incremental fill.
            # Progressive partial fills reach us as a sequence of snapshots
            # (filled=0.001 → 0.002 → 0.003); we record only the delta each call
            # and tag it with a unique trade_id keyed by cumulative filled.
            # The increment is taken against `_recorded_amount`, which spans
            # both the trades-list and synthetic paths — so a fill that already
            # arrived via trade IDs is not double-recorded here.
            filled = float(order["filled"])
            prev = self._recorded_amount.get(order_id, 0.0)
            increment = filled - prev
            if increment <= 1e-12:
                return new_records

            avg_price = float(order.get("average") or order.get("price") or 0)
            cost = increment * avg_price
            rec = TradeRecord(
                order_id=order_id,
                trade_id=f"{order_id}_synth_{filled:.8f}",
                side=side,
                price=avg_price,
                amount=increment,
                cost=cost,
                fee_usdt=0.0,
                timestamp_ms=int(order.get("lastUpdateTimestamp") or order.get("timestamp") or 0),
            )
            if self.record(rec):
                new_records.append(rec)

        return new_records

    # ------------------------------------------------------------------
    # Queries
    # ------------------------------------------------------------------

    def filled_amount(self, order_id: str) -> float:
        """Total BTC filled across all trades for this order."""
        return sum(
            self._trades[tid].amount
            for tid in self._order_trades.get(order_id, [])
        )

    def is_fully_filled(self, order_id: str, expected_amount: float, tol: float = 1e-6) -> bool:
        return abs(self.filled_amount(order_id) - expected_amount) < tol

    def summary(self, order_id: str) -> OrderFillSummary | None:
        tids = self._order_trades.get(order_id)
        if not tids:
            return None
        trades = [self._trades[tid] for tid in tids]
        total_amount = sum(t.amount for t in trades)
        total_cost = sum(t.cost for t in trades)
        total_fees = sum(t.fee_usdt for t in trades)
        avg_price = total_cost / total_amount if total_amount > 0 else 0.0
        return OrderFillSummary(
            order_id=order_id,
            side=trades[0].side,
            total_amount=total_amount,
            total_cost=total_cost,
            total_fees=total_fees,
            avg_price=avg_price,
            trade_count=len(trades),
        )

    def realized_pnl_usdt(self) -> float:
        """Net realized PnL across all recorded trades (sell proceeds minus buy costs)."""
        buys = sum(t.cost + t.fee_usdt for t in self._trades.values() if t.side == "buy")
        sells = sum(t.cost - t.fee_usdt for t in self._trades.values() if t.side == "sell")
        return sells - buys

    def all_trades(self) -> list[TradeRecord]:
        return list(self._trades.values())
