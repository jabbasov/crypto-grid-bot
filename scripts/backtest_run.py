#!/usr/bin/env python3
"""
Backtest runner — fetches historical OHLCV data and runs the grid backtester.

Usage:
    # Single backtest, last 6 months of hourly data
    python scripts/backtest_run.py

    # Custom date range
    python scripts/backtest_run.py --start 2025-01-01 --end 2025-12-31

    # Walk-forward validation
    python scripts/backtest_run.py --walk-forward

    # Override config parameters
    python scripts/backtest_run.py --spacing 1.0 --levels 7 --order-size 50

    # Save results to file
    python scripts/backtest_run.py --output results/backtest_2025.json
"""
import argparse
from html import parser
import json
import os
import sys
import time
from datetime import datetime, timezone

import ccxt
import numpy as np
import pandas as pd

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from bot.backtest import BacktestEngine, WalkForwardValidator
import config as cfg


def fetch_ohlcv(
    symbol: str = "BTC/USDT",
    timeframe: str = "1h",
    start: str | None = None,
    end: str | None = None,
    days: int = 180,
) -> pd.DataFrame:
    """
    Fetch historical OHLCV data from Binance public API (no API key needed).
    Returns DataFrame with columns [open, high, low, close, volume].
    """
    exchange = ccxt.binance()

    if start:
        since = exchange.parse8601(f"{start}T00:00:00Z")
    else:
        since = int((time.time() - days * 86400) * 1000)

    if end:
        end_ms = exchange.parse8601(f"{end}T23:59:59Z")
    else:
        end_ms = int(time.time() * 1000)

    all_bars = []
    print(f"Fetching {symbol} {timeframe} data...")

    while since < end_ms:
        bars = exchange.fetch_ohlcv(symbol, timeframe, since=since, limit=1000)
        if not bars:
            break
        all_bars += bars
        since = bars[-1][0] + 1
        time.sleep(exchange.rateLimit / 1000)
        if len(bars) < 1000:
            break
        dt = datetime.fromtimestamp(bars[-1][0] / 1000, tz=timezone.utc)
        print(f"  ... fetched through {dt.strftime('%Y-%m-%d %H:%M')} ({len(all_bars)} bars)")

    df = pd.DataFrame(all_bars, columns=["timestamp", "open", "high", "low", "close", "volume"])
    df["timestamp"] = pd.to_datetime(df["timestamp"], unit="ms")
    df = df.set_index("timestamp")

    if end:
        end_ts = pd.Timestamp(f"{end} 23:59:59")
        df = df[df.index <= end_ts]

    print(f"Fetched {len(df)} bars: {df.index[0]} -> {df.index[-1]}")
    return df


def get_ohlcv_cached(
    symbol: str,
    timeframe: str,
    start: str | None,
    end: str | None,
    days: int,
) -> pd.DataFrame:
    """Cache-aware wrapper around fetch_ohlcv keyed on (symbol, timeframe, start, end)."""
    if not start or not end:
        return fetch_ohlcv(symbol=symbol, timeframe=timeframe, start=start, end=end, days=days)

    project_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    data_dir = os.path.join(project_root, "data")
    os.makedirs(data_dir, exist_ok=True)

    symbol_clean = symbol.replace("/", "")
    filename = f"{symbol_clean}_{timeframe}_{start}_{end}.csv"
    path = os.path.join(data_dir, filename)
    display_path = f"data/{filename}"
    required_cols = {"open", "high", "low", "close", "volume"}

    if os.path.exists(path):
        try:
            df = pd.read_csv(path, index_col=0, parse_dates=True)
            if not required_cols.issubset(df.columns):
                raise ValueError(f"missing columns {required_cols - set(df.columns)}")
            print(f"[cache] Loaded {display_path}")
            return df
        except Exception as e:
            print(f"[cache] Warning: {display_path} unreadable ({e}); refetching")
            try:
                os.remove(path)
            except OSError:
                pass

    df = fetch_ohlcv(symbol=symbol, timeframe=timeframe, start=start, end=end, days=days)
    df.to_csv(path)
    print(f"[cache] Fetched and saved {display_path}")
    return df


def run_single(df: pd.DataFrame, args) -> dict:
    """Run a single backtest and print results."""
    engine = BacktestEngine(
        ohlcv=df,
        starting_equity=args.equity,
        grid_levels=args.levels,
        grid_spacing_pct=args.spacing,
        order_size_usdt=args.order_size,
        max_deploy_ratio=args.deploy_ratio,
        max_drawdown_pct=args.max_drawdown,
        fee_pct=args.fee,
        slippage_bps=args.slippage,
        recenter_drift_pct=args.recenter_drift,
        seed=args.seed,
    )

    result = engine.run()

    if getattr(args, "dump_trajectory", None):
        os.makedirs(os.path.dirname(args.dump_trajectory) or ".", exist_ok=True)
        pd.DataFrame(engine.trajectory).to_csv(args.dump_trajectory, index=False)
        print(f"Trajectory saved to {args.dump_trajectory}")

    print("\n" + "=" * 60)
    print("BACKTEST RESULT")
    print("=" * 60)
    print(result.summary())

    first_close = float(df["close"].iloc[0])
    last_close = float(df["close"].iloc[-1])
    bh_return = (last_close / first_close - 1) * 100
    print(f"\nBuy & hold return : {bh_return:+.2f}%")
    print(f"Grid advantage    : {result.total_return_pct - bh_return:+.2f}%")

    if result.total_return_pct != 0:
        gross_pnl = result.ending_equity - result.starting_equity + result.total_fees_usdt
        if gross_pnl > 0:
            print(f"Fees / gross PnL  : {result.total_fees_usdt / gross_pnl * 100:.1f}%")

    return {
        "starting_equity": result.starting_equity,
        "ending_equity": result.ending_equity,
        "total_return_pct": result.total_return_pct,
        "max_drawdown_pct": result.max_drawdown_pct,
        "sharpe_ratio": result.sharpe_ratio,
        "total_trades": result.total_trades,
        "win_rate": result.win_rate,
        "total_fees_usdt": result.total_fees_usdt,
        "bh_return_pct": bh_return,
        "period": f"{df.index[0]} → {df.index[-1]}",
        "bars": len(df),
    }


def run_walk_forward(df: pd.DataFrame, args) -> list[dict]:
    """Run walk-forward validation and print per-window results."""
    wf = WalkForwardValidator(
        ohlcv=df,
        train_periods=args.wf_train,
        test_periods=args.wf_test,
        step_periods=args.wf_step,
        starting_equity=args.equity,
        grid_levels=args.levels,
        grid_spacing_pct=args.spacing,
        order_size_usdt=args.order_size,
        max_deploy_ratio=args.deploy_ratio,
        max_drawdown_pct=args.max_drawdown,
        fee_pct=args.fee,
        slippage_bps=args.slippage,
        recenter_drift_pct=args.recenter_drift,
    )

    print(f"\nRunning walk-forward: {args.wf_train}h train / {args.wf_test}h test / {args.wf_step}h step")
    windows = wf.run()

    print("\n" + "=" * 60)
    print("WALK-FORWARD RESULTS")
    print("=" * 60)
    print(f"{'Window':>8} {'Test Return':>12} {'Sharpe':>8} {'Max DD':>8} {'Train Ret':>10}")
    print("-" * 50)

    for i, w in enumerate(windows):
        print(
            f"{i+1:>8} {w['test_return_pct']:>+11.2f}% {w['test_sharpe']:>7.2f} "
            f"{w['test_max_dd']:>7.2f}% {w['train_return_pct']:>+9.2f}%"
        )

    positive = sum(1 for w in windows if w["test_return_pct"] > 0)
    avg_return = np.mean([w["test_return_pct"] for w in windows])
    avg_sharpe = np.mean([w["test_sharpe"] for w in windows])
    worst_dd = min(w["test_max_dd"] for w in windows)

    print("-" * 50)
    print(f"{'Summary':>8} {'avg':>3} {avg_return:>+8.2f}% {avg_sharpe:>7.2f} {worst_dd:>7.2f}%")
    print(f"\n{positive}/{len(windows)} windows profitable")

    if positive < len(windows) * 0.6:
        print("WARNING: Less than 60% of windows are profitable")
    if avg_sharpe < 0.5:
        print("WARNING: Average Sharpe < 0.5")

    return windows


def main():
    parser = argparse.ArgumentParser(description="Grid bot backtester")

    parser.add_argument("--symbol", default="BTC/USDT", help="Trading pair (default: BTC/USDT)")
    parser.add_argument("--start", help="Start date YYYY-MM-DD (default: 180 days ago)")
    parser.add_argument("--end", help="End date YYYY-MM-DD (default: now)")
    parser.add_argument("--days", type=int, default=180, help="Days of history if no --start (default: 180)")
    parser.add_argument("--timeframe", default="1h", help="OHLCV timeframe (default: 1h)")
    parser.add_argument("--data-file", help="Load OHLCV from parquet file instead of fetching")

    parser.add_argument("--equity", type=float, default=500.0, help="Starting equity USDT")
    parser.add_argument("--levels", type=int, default=cfg.GRID_LEVELS, help="Grid levels per side")
    parser.add_argument("--spacing", type=float, default=cfg.GRID_SPACING_PCT, help="Grid spacing %%")
    parser.add_argument("--order-size", type=float, default=None, help="Order size USDT (overrides fraction)")
    parser.add_argument("--order-size-fraction", type=float, default=cfg.ORDER_SIZE_FRACTION,
                        help="Order size as fraction of deployable (default: 0.03)")
    parser.add_argument("--deploy-ratio", type=float, default=cfg.DEPLOY_RATIO, help="Deploy ratio")
    parser.add_argument("--max-drawdown", type=float, default=cfg.MAX_DRAWDOWN_PCT, help="Max drawdown %%")
    parser.add_argument("--fee", type=float, default=cfg.TAKER_FEE_PCT, help="Taker fee %%")
    parser.add_argument("--slippage", type=float, default=cfg.SLIPPAGE_BPS, help="Slippage bps")
    parser.add_argument("--recenter-drift", type=float, default=cfg.RECENTER_DRIFT_PCT, help="Recenter drift %%")

    parser.add_argument("--walk-forward", action="store_true", help="Run walk-forward validation")
    parser.add_argument("--wf-train", type=int, default=24*30*3, help="WF train hours (default: 3 months)")
    parser.add_argument("--wf-test", type=int, default=24*30, help="WF test hours (default: 1 month)")
    parser.add_argument("--wf-step", type=int, default=24*30, help="WF step hours (default: 1 month)")

    parser.add_argument("--output", help="Save results to JSON file")
    parser.add_argument("--save-data", help="Save fetched OHLCV to parquet for reuse")
    parser.add_argument("--seed", type=int, default=None)
    parser.add_argument("--dump-trajectory", help="Write per-bar cash/inventory/order trajectory to CSV")

    args = parser.parse_args()

    if args.data_file:
        print(f"Loading data from {args.data_file}")
        if args.data_file.endswith(".parquet"):
            df = pd.read_parquet(args.data_file)
        else:
            df = pd.read_csv(args.data_file, parse_dates=True, index_col=0)
        if "timestamp" in df.columns:
            df["timestamp"] = pd.to_datetime(df["timestamp"])
            df = df.set_index("timestamp")
    else:
        df = get_ohlcv_cached(
            symbol=args.symbol,
            timeframe=args.timeframe,
            start=args.start,
            end=args.end,
            days=args.days,
        )

    if args.save_data:
        os.makedirs(os.path.dirname(args.save_data) or ".", exist_ok=True)
        if args.save_data.endswith(".parquet"):
            df.to_parquet(args.save_data)
        else:
            df.to_csv(args.save_data)
        print(f"Data saved to {args.save_data}")

    if args.order_size is None:
        args.order_size = args.equity * args.deploy_ratio * args.order_size_fraction
        args.order_size = max(cfg.ORDER_SIZE_MIN_USDT, min(cfg.ORDER_SIZE_MAX_USDT, args.order_size))
        sizing_mode = f"fraction={args.order_size_fraction}"
    else:
        sizing_mode = "fixed"

    print(f"\nConfig: equity=${args.equity} levels={args.levels} spacing={args.spacing}% "
          f"size=${args.order_size:.2f} ({sizing_mode}) fee={args.fee}% slip={args.slippage}bps")

    if args.walk_forward:
        results = run_walk_forward(df, args)
    else:
        results = run_single(df, args)

    if args.output:
        os.makedirs(os.path.dirname(args.output) or ".", exist_ok=True)
        with open(args.output, "w") as f:
            json.dump(results, f, indent=2, default=str)
        print(f"\nResults saved to {args.output}")


if __name__ == "__main__":
    main()
