"""
Event-driven backtesting framework v2 — no stop-losses, fee-aware, conservative fills.

Changes from v1:
  - Stop-loss orders removed (consistent with grid v2 portfolio-level risk)
  - Fill model uses a stochastic touch probability + adverse selection penalty:
    a bar that touches our price fills only some of the time, and when it does
    fill the price is slightly worse than the limit. This models queue position
    and informed flow more realistically than "every touch fills at the quote."
  - A configurable fraction of fills are charged the taker fee to account for
    self-trades and exchange routing where the grid accidentally crosses the spread.
  - Re-centering charges a per-order bp cost (cancel + replace is not free).
  - Seeded RNG for reproducibility.
  - Fee applied to both legs of every round-trip.
  - Inventory accounting with mark-to-market equity curve.
"""
import logging
import random
from dataclasses import dataclass, field

import numpy as np
import pandas as pd

logger = logging.getLogger(__name__)


@dataclass
class BacktestOrder:
    order_id: int
    side: str
    price: float
    amount: float
    bar_index: int
    filled: bool = False
    fill_price: float = 0.0
    fill_bar: int = -1


@dataclass
class BacktestResult:
    equity_curve: pd.Series
    trades: list[dict]
    starting_equity: float
    ending_equity: float
    total_return_pct: float
    max_drawdown_pct: float
    sharpe_ratio: float
    total_trades: int
    round_trips: int
    win_rate: float
    avg_win_usdt: float
    avg_loss_usdt: float
    total_fees_usdt: float
    final_cash: float
    final_inventory_btc: float
    final_inventory_value_usdt: float
    rejected_fills: int = 0
    rejected_buys_no_cash: int = 0
    rejected_sells_no_inventory: int = 0
    rejected_buys_no_reserve: int = 0
    rejected_sells_no_reserve: int = 0

    def summary(self) -> str:
        return "\n".join([
            f"Starting equity : {self.starting_equity:.2f} USDT",
            f"Ending equity   : {self.ending_equity:.2f} USDT",
            f"Total return    : {self.total_return_pct:+.2f}%",
            f"Max drawdown    : {self.max_drawdown_pct:.2f}%",
            f"Sharpe ratio    : {self.sharpe_ratio:.3f}",
            f"Total fills     : {self.total_trades}",
            f"Rejected fills  : {self.rejected_fills}",
            f"Rejected buys (no cash)     : {self.rejected_buys_no_cash}",
            f"Rejected sells (no inventory): {self.rejected_sells_no_inventory}",
            f"Rejected buys (no reserve)  : {self.rejected_buys_no_reserve}",
            f"Rejected sells (no reserve) : {self.rejected_sells_no_reserve}",
            f"Round trips     : {self.round_trips}",
            f"Win rate        : {self.win_rate:.1%}",
            f"Avg win         : {self.avg_win_usdt:+.4f} USDT",
            f"Avg loss        : {self.avg_loss_usdt:+.4f} USDT",
            f"Total fees      : {self.total_fees_usdt:.4f} USDT",
            f"Final cash      : {self.final_cash:.2f} USDT",
            f"Final inventory : {self.final_inventory_btc:.6f} BTC",
            f"Inventory value : {self.final_inventory_value_usdt:.2f} USDT",
        ])


class BacktestEngine:
    """
    Conservative grid backtest:
      - Buy fills when bar low <= order price; fill price = order price
        (conservative: assumes maker fill, not better)
      - Sell fills when bar high >= order price; fill price = order price
      - Slippage applied after fill determination
      - Taker fee on every fill
      - Orders placed on bar N can fill from bar N+1 onward (no look-ahead)
      - No stop-loss orders (portfolio-level drawdown halt only)
      - Re-centering when price drifts beyond recenter threshold
      - Mark-to-market equity curve using inventory valuation
    """

    def __init__(
        self,
        ohlcv: pd.DataFrame,
        starting_equity: float = 500.0,
        grid_levels: int = 5,
        grid_spacing_pct: float = 0.8,
        order_size_usdt: float = 50.0,
        max_deploy_ratio: float = 0.80,
        max_drawdown_pct: float = 8.0,
        fee_pct: float = 0.10,
        slippage_bps: float = 15.0,
        recenter_drift_pct: float = 3.0,
        # Fidelity knobs — see module docstring.
        fill_probability_on_touch: float = 0.50,
        taker_fraction: float = 0.35,
        recenter_order_cost_bps: float = 1.0,
        adverse_selection_bps: float = 3.0,
        seed: int | None = None,
    ):
        self.ohlcv = ohlcv.copy()
        self.starting_equity = starting_equity
        self.grid_levels = grid_levels
        self.spacing = grid_spacing_pct / 100
        self.order_size_usdt = order_size_usdt
        self.max_deploy_ratio = max_deploy_ratio
        self.max_drawdown_pct = max_drawdown_pct
        self.fee = fee_pct / 100
        self.slippage = slippage_bps / 10_000
        self.recenter_drift = recenter_drift_pct / 100

        self.fill_probability_on_touch = fill_probability_on_touch
        self.taker_fraction = taker_fraction
        self.recenter_order_cost_bps = recenter_order_cost_bps
        self.adverse_selection = adverse_selection_bps / 10_000
        self._rng = random.Random(seed)

        self._cash = starting_equity
        self._inventory_btc = 0.0
        self._inventory_cost = 0.0
        self._peak_equity = starting_equity
        self._total_fees = 0.0
        self._orders: list[BacktestOrder] = []
        self._next_id = 0
        self._filled_trades: list[dict] = []
        self._grid_mid = 0.0
        self._halted = False
        self._rejected_fills = 0
        self._rejection_counts: dict[str, int] = {
            "buy_no_cash": 0,
            "sell_no_inventory": 0,
            "buy_no_reserve": 0,
            "sell_no_reserve": 0,
        }
        self._reserved_cash: float = 0.0
        self._reserved_inventory: float = 0.0
        self._trajectory: list[dict] = []

    def _mtm_equity(self, mark_price: float) -> float:
        return self._cash + self._inventory_btc * mark_price

    @property
    def trajectory(self) -> list[dict]:
        return self._trajectory

    def run(self) -> BacktestResult:
        equity_series: list[float] = []
        bars = self.ohlcv

        first_close = float(bars["close"].iloc[0])
        self._build_grid(first_close, bar_index=0)

        for i, (_, bar) in enumerate(bars.iterrows()):
            if self._halted:
                c = float(bar["close"])
                equity_series.append(self._mtm_equity(c))
                continue

            h, l, c = float(bar["high"]), float(bar["low"]), float(bar["close"])
            self._process_fills(i, h, l)

            # Re-centering check
            if self._grid_mid > 0:
                drift = abs(c - self._grid_mid) / self._grid_mid
                if drift >= self.recenter_drift:
                    # Refund reservations on cancelled orders before clearing.
                    for o in self._orders:
                        if o.filled:
                            continue
                        if o.side == "buy":
                            self._reserved_cash -= o.price * o.amount
                        else:
                            self._reserved_inventory -= o.amount
                    self._reserved_cash = max(0.0, self._reserved_cash)
                    self._reserved_inventory = max(0.0, self._reserved_inventory)
                    self._orders.clear()
                    self._build_grid(c, bar_index=i, is_recenter=True)

            equity_series.append(self._mtm_equity(c))

            open_buys = sum(1 for o in self._orders if o.side == "buy" and not o.filled)
            open_sells = sum(1 for o in self._orders if o.side == "sell" and not o.filled)
            committed_buy_capital = sum(
                o.price * o.amount
                for o in self._orders
                if o.side == "buy" and not o.filled
            )
            self._trajectory.append({
                "bar": i,
                "close": c,
                "cash": self._cash,
                "inventory_btc": self._inventory_btc,
                "open_orders": len(self._orders),
                "open_buys": open_buys,
                "open_sells": open_sells,
                "committed_buy_capital": committed_buy_capital,
                "rejected_so_far_buy": self._rejection_counts["buy_no_cash"],
                "rejected_so_far_sell": self._rejection_counts["sell_no_inventory"],
            })

        return self._build_result(pd.Series(equity_series, index=bars.index))

    def _build_grid(self, mid: float, bar_index: int, is_recenter: bool = False) -> None:
        self._grid_mid = mid
        amount = round(self.order_size_usdt / mid, 6)
        cap = self._mtm_equity(mid) * self.max_deploy_ratio
        used = 0.0

        # Charge a flat per-order cost on re-center to model cancel/replace
        # slippage that the naive backtest would otherwise ignore.
        recenter_cost_rate = (
            self.recenter_order_cost_bps / 10_000 if is_recenter else 0.0
        )

        for i in range(1, self.grid_levels + 1):
            buy_price = round(mid * (1 - self.spacing * i), 2)
            cost = amount * buy_price
            if used + cost <= cap:
                self._place_order("buy", buy_price, amount, bar_index)
                used += cost
                if recenter_cost_rate:
                    self._total_fees += buy_price * amount * recenter_cost_rate
            sell_price = round(mid * (1 + self.spacing * i), 2)
            self._place_order("sell", sell_price, amount, bar_index)
            if recenter_cost_rate:
                self._total_fees += sell_price * amount * recenter_cost_rate

    def _process_fills(self, bar_index: int, h: float, l: float) -> None:
        for order in list(self._orders):
            if order.filled or order.bar_index >= bar_index:
                continue

            fill_price = self._check_fill(order, h, l)
            if fill_price is None:
                continue

            # Apply slippage adversarially
            if order.side == "buy":
                fill_price *= (1 + self.slippage)
            else:
                fill_price *= (1 - self.slippage)

            # Some fraction of fills end up paying the taker fee (spread crosses,
            # routing, self-trades). Double the fee for those.
            fee_multiplier = 2.0 if self._rng.random() < self.taker_fraction else 1.0
            fee_cost = fill_price * order.amount * self.fee * fee_multiplier
            pnl = 0.0

            if order.side == "buy":
                total_cost = fill_price * order.amount + fee_cost
                if self._cash < total_cost:
                    # Safety net: reservation should prevent this. The order
                    # stays live (and reserved) for retry on a later bar.
                    self._rejected_fills += 1
                    self._rejection_counts["buy_no_cash"] += 1
                    continue
                # Fill succeeded — release the reservation made at placement.
                # Reservation used the limit price; cash deduction uses
                # fill_price + fee. The small mismatch is absorbed into cash.
                self._reserved_cash = max(
                    0.0, self._reserved_cash - order.price * order.amount
                )
                self._total_fees += fee_cost
                self._cash -= total_cost
                self._inventory_btc += order.amount
                self._inventory_cost += fill_price * order.amount
            else:
                if self._inventory_btc < order.amount:
                    # Safety net: reservation should prevent this. The order
                    # stays live (and reserved) for retry on a later bar.
                    self._rejected_fills += 1
                    self._rejection_counts["sell_no_inventory"] += 1
                    continue
                # Fill succeeded — release the inventory reservation.
                self._reserved_inventory = max(
                    0.0, self._reserved_inventory - order.amount
                )
                self._total_fees += fee_cost
                proceeds = fill_price * order.amount
                self._cash += (proceeds - fee_cost)
                # Compute realized PnL using average cost basis
                avg_cost = self._inventory_cost / self._inventory_btc
                cost_basis = avg_cost * order.amount
                sold_fraction = order.amount / self._inventory_btc
                self._inventory_cost = max(0.0, self._inventory_cost * (1 - sold_fraction))
                self._inventory_btc -= order.amount
                pnl = proceeds - cost_basis - fee_cost

            order.filled = True
            order.fill_price = fill_price
            order.fill_bar = bar_index
            self._orders.remove(order)

            self._filled_trades.append({
                "bar": bar_index, "side": order.side,
                "price": fill_price, "amount": order.amount,
                "pnl": round(pnl, 6), "fee": round(fee_cost, 6),
            })

            # Drawdown check uses mark-to-market
            mtm = self._mtm_equity(fill_price)
            self._peak_equity = max(self._peak_equity, mtm)
            dd = (self._peak_equity - mtm) / self._peak_equity * 100
            if dd >= self.max_drawdown_pct:
                self._halted = True
                return

            self._on_fill(order, fill_price, bar_index)

    def _check_fill(self, order: BacktestOrder, h: float, l: float) -> float | None:
        """Stochastic fill model. A bar touching our limit fills only some
        of the time (queue position), and the ones that do fill suffer a
        small adverse-selection penalty (the market kept moving past us)."""
        touched = (
            (order.side == "buy" and l <= order.price) or
            (order.side == "sell" and h >= order.price)
        )
        if not touched:
            return None
        if self._rng.random() > self.fill_probability_on_touch:
            return None
        if order.side == "buy":
            return order.price * (1 + self.adverse_selection)
        return order.price * (1 - self.adverse_selection)

    def _on_fill(self, filled: BacktestOrder, fill_price: float, bar_index: int) -> None:
        if filled.side == "buy":
            sell_price = round(fill_price * (1 + self.spacing), 2)
            self._place_order("sell", sell_price, filled.amount, bar_index)
        elif filled.side == "sell":
            buy_price = round(fill_price * (1 - self.spacing), 2)
            self._place_order("buy", buy_price, filled.amount, bar_index)

    def _place_order(self, side: str, price: float, amount: float, bar_index: int) -> None:
        # Buy orders must have unencumbered cash to back them. This mirrors
        # the live RiskManager's reserve_capital/release_capital pattern: a
        # placed order has an exclusive claim on its notional until it fills
        # or is cancelled. Without this, multiple open buys can collectively
        # promise more cash than exists, and the engine ends up rejecting
        # them at fill time — starving the inventory-replenishment chain.
        if side == "buy":
            cost = price * amount
            if self._cash - self._reserved_cash < cost:
                self._rejection_counts["buy_no_reserve"] += 1
                return
            self._reserved_cash += cost
        else:
            # Sell orders must have unencumbered inventory. A live spot
            # exchange would reject a sell with insufficient asset balance
            # at order placement; the backtest must mirror that or it
            # produces ghost sells (the initial grid and every re-center
            # would otherwise place 5 unbacked sells that get touched by
            # later bars and "fill" against zero inventory).
            if self._inventory_btc - self._reserved_inventory < amount:
                self._rejection_counts["sell_no_reserve"] += 1
                return
            self._reserved_inventory += amount
        self._orders.append(BacktestOrder(
            order_id=self._next_id, side=side,
            price=price, amount=amount, bar_index=bar_index,
        ))
        self._next_id += 1

    def _build_result(self, equity_curve: pd.Series) -> BacktestResult:
        returns = equity_curve.pct_change().dropna()
        sharpe = (
            float(returns.mean() / returns.std() * np.sqrt(len(returns)))
            if len(returns) > 1 and returns.std() > 0 else 0.0
        )
        roll_max = equity_curve.cummax()
        drawdown = (equity_curve - roll_max) / roll_max * 100
        max_dd = float(drawdown.min())

        # Round-trip metrics: only sells carry realized PnL. Buy fills have
        # pnl == 0 by construction, so including them in the denominator
        # halves the reported win rate.
        sells = [t for t in self._filled_trades if t["side"] == "sell"]
        wins = [t["pnl"] for t in sells if t["pnl"] > 0]
        losses = [t["pnl"] for t in sells if t["pnl"] <= 0]
        round_trips = len(sells)
        n = len(self._filled_trades)

        last_close = float(self.ohlcv["close"].iloc[-1])

        return BacktestResult(
            equity_curve=equity_curve,
            trades=self._filled_trades,
            starting_equity=self.starting_equity,
            ending_equity=float(equity_curve.iloc[-1]),
            total_return_pct=float((equity_curve.iloc[-1] / self.starting_equity - 1) * 100),
            max_drawdown_pct=max_dd,
            sharpe_ratio=sharpe,
            total_trades=n,
            round_trips=round_trips,
            win_rate=len(wins) / round_trips if round_trips > 0 else 0.0,
            avg_win_usdt=float(np.mean(wins)) if wins else 0.0,
            avg_loss_usdt=float(np.mean(losses)) if losses else 0.0,
            total_fees_usdt=self._total_fees,
            final_cash=self._cash,
            final_inventory_btc=self._inventory_btc,
            final_inventory_value_usdt=self._inventory_btc * last_close,
            rejected_fills=self._rejected_fills,
            rejected_buys_no_cash=self._rejection_counts["buy_no_cash"],
            rejected_sells_no_inventory=self._rejection_counts["sell_no_inventory"],
            rejected_buys_no_reserve=self._rejection_counts["buy_no_reserve"],
            rejected_sells_no_reserve=self._rejection_counts["sell_no_reserve"],
        )


class WalkForwardValidator:
    def __init__(
        self, ohlcv: pd.DataFrame,
        train_periods: int = 720, test_periods: int = 168,
        step_periods: int = 168, **engine_kwargs,
    ):
        self.ohlcv = ohlcv
        self.train_periods = train_periods
        self.test_periods = test_periods
        self.step_periods = step_periods
        self.engine_kwargs = engine_kwargs

    def run(self) -> list[dict]:
        results = []
        n = len(self.ohlcv)
        start = 0
        while start + self.train_periods + self.test_periods <= n:
            train_end = start + self.train_periods
            test_end = train_end + self.test_periods
            train = BacktestEngine(self.ohlcv.iloc[start:train_end], **self.engine_kwargs).run()
            test = BacktestEngine(self.ohlcv.iloc[train_end:test_end], **self.engine_kwargs).run()
            results.append({
                "window_start": str(self.ohlcv.index[start]),
                "test_end": str(self.ohlcv.index[test_end - 1]),
                "train_return_pct": train.total_return_pct,
                "test_return_pct": test.total_return_pct,
                "train_sharpe": train.sharpe_ratio,
                "test_sharpe": test.sharpe_ratio,
                "test_max_dd": test.max_drawdown_pct,
            })
            start += self.step_periods
        return results
