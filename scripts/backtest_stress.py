#!/usr/bin/env python3
"""
Stress-test the grid across historically hard regimes using the realistic fill
model (Task 7 defaults). Look at this output before committing real capital.

Regimes covered:
  - 2020-03  COVID crash (violent drawdown + regime shift)
  - 2021-05  China ban + Elon flip (trend break, cascade liquidations)
  - 2022-05  Luna collapse (contagion + systemic vol)
  - 2022-11  FTX blowup (exchange-risk wick, sustained selloff)
  - 2023     low-vol chop (the best case for grids)
  - 2024     mixed full year (trend + range + halving)

For each regime we run walk-forward with one month train / one month test so
each test window is out-of-sample relative to its training slice, then aggregate
test-window statistics. The "consistency" column is the mean/std of the per-
window test Sharpe — higher is better, meaning the strategy is not regime-
dependent.

Usage:
    python scripts/backtest_stress.py                 # fetches all periods
    python scripts/backtest_stress.py --data-dir data # loads cached parquet
    python scripts/backtest_stress.py --output results/stress.json
"""
import argparse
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


REGIMES = [
    ("2020-03_covid",   "2020-02-15", "2020-04-30"),
    ("2021-05_china",   "2021-04-15", "2021-07-31"),
    ("2022-05_luna",    "2022-04-15", "2022-07-15"),
    ("2022-11_ftx",     "2022-10-15", "2023-01-15"),
    ("2023_lowvol",     "2023-01-01", "2023-12-31"),
    ("2024_mixed",      "2024-01-01", "2024-12-31"),
]


# Task 7 realistic defaults — do not silently relax these.
ENGINE_KWARGS = {
    "starting_equity": 500.0,
    "grid_levels": 5,
    "grid_spacing_pct": 0.8,
    "order_size_usdt": 50.0,
    "max_deploy_ratio": 0.80,
    "max_drawdown_pct": 8.0,
    "fee_pct": 0.10,
    "slippage_bps": 15.0,
    "recenter_drift_pct": 3.0,
    "fill_probability_on_touch": 0.50,
    "taker_fraction": 0.35,
    "recenter_order_cost_bps": 1.0,
    "adverse_selection_bps": 3.0,
    "seed": 42,
}


def fetch(symbol: str, start: str, end: str, timeframe: str = "1h") -> pd.DataFrame:
    ex = ccxt.binance()
    since = ex.parse8601(f"{start}T00:00:00Z")
    end_ms = ex.parse8601(f"{end}T23:59:59Z")
    bars: list = []
    while since < end_ms:
        batch = ex.fetch_ohlcv(symbol, timeframe, since=since, limit=1000)
        if not batch:
            break
        bars += batch
        since = batch[-1][0] + 1
        time.sleep(ex.rateLimit / 1000)
        if len(bars) and bars[-1][0] >= end_ms:
            break
        if len(batch) < 1000:
            break
    df = pd.DataFrame(bars, columns=["timestamp", "open", "high", "low", "close", "volume"])
    df["timestamp"] = pd.to_datetime(df["timestamp"], unit="ms")
    df = df.set_index("timestamp")
    end_ts = pd.Timestamp(f"{end} 23:59:59")
    return df[df.index <= end_ts]


def load_or_fetch(name: str, start: str, end: str, data_dir: str | None,
                  symbol: str = "BTC/USDT") -> pd.DataFrame:
    if data_dir:
        path = os.path.join(data_dir, f"{symbol.replace('/', '_')}_{name}.parquet")
        if os.path.exists(path):
            return pd.read_parquet(path)
    df = fetch(symbol, start, end)
    if data_dir and len(df) > 0:
        os.makedirs(data_dir, exist_ok=True)
        path = os.path.join(data_dir, f"{symbol.replace('/', '_')}_{name}.parquet")
        df.to_parquet(path)
    return df


def run_regime(name: str, df: pd.DataFrame, train_h: int, test_h: int,
               step_h: int) -> dict:
    if len(df) < train_h + test_h:
        return {"name": name, "error": f"insufficient bars ({len(df)})"}

    wf = WalkForwardValidator(
        ohlcv=df,
        train_periods=train_h,
        test_periods=test_h,
        step_periods=step_h,
        **ENGINE_KWARGS,
    )
    windows = wf.run()
    if not windows:
        return {"name": name, "error": "no walk-forward windows produced"}

    test_returns = np.array([w["test_return_pct"] for w in windows])
    test_sharpes = np.array([w["test_sharpe"] for w in windows])
    test_dds = np.array([w["test_max_dd"] for w in windows])

    # Also run single-pass over the whole regime so we can report a headline
    # number next to the walk-forward summary.
    engine = BacktestEngine(ohlcv=df, **ENGINE_KWARGS)
    headline = engine.run()

    return {
        "name": name,
        "bars": len(df),
        "windows": len(windows),
        "avg_test_return_pct": float(test_returns.mean()),
        "avg_test_sharpe": float(test_sharpes.mean()),
        "std_test_sharpe": float(test_sharpes.std(ddof=0)),
        "worst_test_dd_pct": float(test_dds.min()),
        "profitable_windows": int(np.sum(test_returns > 0)),
        "headline_return_pct": headline.total_return_pct,
        "headline_sharpe": headline.sharpe_ratio,
        "headline_max_dd_pct": headline.max_drawdown_pct,
        "headline_round_trips": headline.round_trips,
        "headline_win_rate": headline.win_rate,
        "windows_detail": windows,
    }


def print_table(rows: list[dict]) -> None:
    header = (
        f"{'Regime':<20} {'Bars':>6} {'Win':>4} "
        f"{'Hd Ret%':>9} {'Hd Shp':>7} {'Hd DD%':>7} "
        f"{'Avg TestRet%':>13} {'Avg TestShp':>12} {'StdShp':>7} {'WorstDD%':>9}"
    )
    print(header)
    print("-" * len(header))
    for r in rows:
        if r.get("error"):
            print(f"{r['name']:<20} ERROR {r['error']}")
            continue
        profitable = f"{r['profitable_windows']}/{r['windows']}"
        print(
            f"{r['name']:<20} {r['bars']:>6} {profitable:>4} "
            f"{r['headline_return_pct']:>+8.2f}% {r['headline_sharpe']:>7.2f} "
            f"{r['headline_max_dd_pct']:>6.2f}% "
            f"{r['avg_test_return_pct']:>+12.2f}% {r['avg_test_sharpe']:>12.2f} "
            f"{r['std_test_sharpe']:>7.2f} {r['worst_test_dd_pct']:>8.2f}%"
        )


def main() -> int:
    p = argparse.ArgumentParser()
    p.add_argument("--symbol", default="BTC/USDT")
    p.add_argument("--data-dir", default="data", help="Cache dir for parquet files")
    p.add_argument("--no-cache", action="store_true", help="Ignore cached parquet")
    p.add_argument("--wf-train", type=int, default=24 * 30, help="WF train hours")
    p.add_argument("--wf-test", type=int, default=24 * 14, help="WF test hours")
    p.add_argument("--wf-step", type=int, default=24 * 14, help="WF step hours")
    p.add_argument("--output", help="Write per-regime JSON summary to this path")
    p.add_argument("--only", help="Comma-separated regime names to run")
    args = p.parse_args()

    data_dir = None if args.no_cache else args.data_dir
    only = set(args.only.split(",")) if args.only else None

    rows: list[dict] = []
    for name, start, end in REGIMES:
        if only and name not in only:
            continue
        print(f"\n=== {name}  ({start} → {end}) ===")
        df = load_or_fetch(name, start, end, data_dir, args.symbol)
        print(f"  loaded {len(df)} bars")
        result = run_regime(name, df, args.wf_train, args.wf_test, args.wf_step)
        rows.append(result)

    print("\n" + "=" * 80)
    print("STRESS TEST SUMMARY (realistic fill model, seed=42)")
    print("=" * 80)
    print_table(rows)

    # Cross-regime consistency — the Sharpe of the per-regime avg test Sharpes.
    sharpes = [r["avg_test_sharpe"] for r in rows if "error" not in r]
    if len(sharpes) >= 2:
        mean_s = float(np.mean(sharpes))
        std_s = float(np.std(sharpes, ddof=0)) or 1e-9
        print("\nCross-regime consistency:")
        print(f"  mean avg test Sharpe : {mean_s:+.3f}")
        print(f"  std  avg test Sharpe : {std_s:.3f}")
        print(f"  IR of regime Sharpes : {mean_s / std_s:+.3f}")
        if mean_s < 0.5:
            print("  WARNING: mean test Sharpe < 0.5 — strategy is not robust.")
        if std_s > abs(mean_s):
            print("  WARNING: regime Sharpes are less consistent than their mean.")

    if args.output:
        os.makedirs(os.path.dirname(args.output) or ".", exist_ok=True)
        with open(args.output, "w") as f:
            json.dump(rows, f, indent=2, default=str)
        print(f"\nResults saved to {args.output}")

    return 0


if __name__ == "__main__":
    sys.exit(main())
