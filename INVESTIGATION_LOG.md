# Backtest Engine Diagnostic Investigation

## Pre-flight note

While modifying `scripts/backtest_run.py` to wire the new `--dump-trajectory`
flag, I noticed `run_single` was *not* passing `args.seed` through to
`BacktestEngine`. Every prior run flagged with `--seed <N>` was actually
unseeded (engine RNG defaulted to `None`). I fixed this in passing — without
it, none of the seeded checkpoints would be reproducible. This affects the
baseline numbers we're comparing against; the canonical `--seed 1` run on the
fixed code may not match historical "-39%" exactly.

(`run_walk_forward` has the same bug — left untouched, since walk-forward isn't
in scope for this investigation.)

---

## Checkpoint 1 + 2 + 3 — Diagnostic baseline (no behavior change)

Steps 1, 2, and 3 only add telemetry, so I gathered all three checkpoints from
a single run.

**Command**

```
.venv/Scripts/python.exe scripts/backtest_run.py \
  --start 2025-01-01 --end 2026-04-17 \
  --equity 500 --seed 1 --max-drawdown 99 \
  --dump-trajectory traj_seed1.csv
```

(seed 1 was reproducibly applied for the first time in this run)

### Result summary

| Metric                          | Value     |
|---------------------------------|-----------|
| Bars                            | 11,328    |
| Total fills                     | 4,315     |
| Total return                    | -37.78%   |
| Buy & hold (BTC -18.36%)        | -18.36%   |
| `rejected_buys_no_cash`         | 90        |
| `rejected_sells_no_inventory`   | 1,058     |
| sell-rej : buy-rej              | **11.8 : 1** |
| Final cash                      | 306.63    |
| Final inventory                 | 0.000058 BTC (4.47 USDT) |
| Total fees                      | 71.87     |

### Trajectory snapshot (per-bar telemetry)

| Bar    | close   | cash   | inv (BTC) | open_buys | open_sells | committed_buy | rej_buy | rej_sell |
|--------|---------|--------|-----------|-----------|------------|---------------|---------|----------|
| 0      | 94,401  | 500.00 | 0.0       | 5         | 5          | 59.05         | 0       | 0        |
| 9      | 93,413  | 464.33 | 0.000381  | 2         | 8          | 23.44         | 0       | 0        |
| 95     | 98,220  | 500.19 | **0.0**   | 5         | 5          | 58.97         | 0       | **53**   |
| 500    | 103,943 | 483.66 | 0.000152  | 7         | 3          | 83.70         | 0       | 174      |
| 1000   | 96,365  | 421.18 | 0.000721  | 8         | 2          | 95.13         | 0       | 195      |
| 11,327 | 77,072  | 306.63 | 0.000058  | 5         | 5          | 59.04         | 90      | 1,058    |

### Aggregates

- `cash` ranges 5.08 → 500.19. Briefly drops near zero, but mostly mid-range.
- `inventory_btc` ranges 0.0 → 0.004919. Frequently zero or near-zero.
- `inventory == 0` first reached around bar ~95, repeatedly thereafter.
- `max committed_buy_capital` = **120.16 USDT** (vs starting cash 500).
- `max committed_buy_capital / cash` ratio = **11.08**.
- Bars where `committed_buy_capital > cash` = **242** (~2.1% of run).
- Rejection slope: sell-rejections accumulate steadily across the entire run
  (53 by bar 95, 174 by bar 500, 195 by bar 1000, 1058 by end). Buy-rejections
  only appear toward the end (90 total).

### Interpretation

**Per the per-step interpretation guides:**

- **Step 1** sells:buys reject ratio is 11.8:1, far above the 3:1 threshold —
  *"engine is selling its inventory faster than it can replace, the bug is on
  the buy side."*
- **Step 2** inventory drops to 0 by ~bar 95 and oscillates near zero
  thereafter; cash mostly stays mid-range. *"Engine over-sells. Buys aren't
  replenishing"* fits.
- **Step 3** committed-buy capital regularly exceeds cash (242 bars, max 11x).
  Per the guide, this confirms over-commitment → proceed to Step 4.

**Additional observation (not in the original hypothesis):** the bulk of
sell-rejections come early (53 by bar 95). At that point inventory has just
collapsed to 0 but `open_sells = 5`. Five of the original 5 grid sells from
`_build_grid` are still in the book — they were placed at startup with **zero
inventory backing**. Re-centering events repeat this: `_orders.clear()`
followed by `_build_grid` places 5 fresh sells regardless of current
inventory. So a meaningful share of the 1,058 sell-rejections is "ghost
sells" that should never have been placed, not just "sells that ran out of
inventory mid-strategy".

This is a sell-side analog of the buy-side over-commitment. Step 4 still
applies (Step 3 confirmed buy-side over-commitment). Sell-side will need
Step 5.

---

## Checkpoint 4 — Buy-side cash reservation (`_reserved_cash`)

Mirrored the live `RiskManager.reserve_capital`/`release_capital` pattern in
`BacktestEngine`:

- `_place_order` for buys checks `_cash - _reserved_cash >= cost`; rejects to
  a new `buy_no_reserve` counter and increments `_reserved_cash` on success.
- `_process_fills` releases the reservation on a successful buy fill.
- The re-center clear refunds reservations on cancelled buys before
  `_orders.clear()`.
- The fill-time `cash < total_cost` branch is kept as a safety net (does
  *not* release reservation — order remains live).

### Sideways result (`--seed 1 --start 2025-01-01 --end 2026-04-17`)

| Metric                          | Before Step 4 | After Step 4 |
|---------------------------------|--------------:|-------------:|
| Total return                    |       -37.78% |      -39.79% |
| `rejected_buys_no_cash`         |            90 |            0 |
| `rejected_buys_no_reserve`      |             — |           60 |
| `rejected_sells_no_inventory`   |         1,058 |        1,132 |
| Bars where committed > cash     |           242 |        **0** |
| Max committed/cash ratio        |         11.08 |         0.97 |
| Max committed_buy_capital       |        120.16 |       120.16 |

### Uptrend result (`--start 2024-10-01 --end 2024-12-31`)

| Metric         | Before Step 4 | After Step 4 |
|----------------|--------------:|-------------:|
| Total return   |             — |      -1.63%  |
| BTC B&H        |        +47.3% |       +47.3% |

### Interpretation

- Buy reservation works precisely as intended: zero bars with committed >
  cash post-fix; the safety-net path (`buy_no_cash`) never fires; 60 buys
  prevented at placement.
- The strategy outcome did **not** improve materially (-37.78% → -39.79%).
  The hypothesis that "starved-buy → starved-inventory → starved-sell" was
  the dominant failure mode is **refuted** by the data: only 60 buys would
  have been over-committed, vs 1,058+ sell-rejections. The strategy's
  losses come from a different cause.
- Uptrend stayed at -1.6% (vs the user's expected -1.5% to -5%). Critically,
  it did **not** snap back to +50%, so the original ghost-trade bug has
  not regressed.
- Sell-rejections actually crept up slightly (1,058 → 1,132) because
  rejecting some buys at placement leaves slightly less inventory to back
  later sells. This points squarely at the sell-side as the dominant issue
  → proceed to Step 5.

---

## Checkpoint 5 — Sell-side inventory reservation (`_reserved_inventory`)

The 1,132 fill-time sell-rejections were dominated by **ghost sells** —
orders placed by `_build_grid` (initial grid + every re-center) without
checking inventory. A live spot exchange would reject these at order
placement; the backtest must mirror that behavior.

Added `_reserved_inventory` mirroring the cash-reservation pattern:

- `_place_order` for sells checks `_inventory_btc - _reserved_inventory >=
  amount`; rejects to a new `sell_no_reserve` counter and reserves on
  success.
- `_process_fills` releases inventory reservation on successful sell fill.
- Re-center clear refunds inventory reservations on cancelled sells.
- Fill-time `inventory < amount` branch retained as safety net (does *not*
  release reservation).

### Sideways result

| Metric                          | Pre-fix | After Step 4 | After Step 5 |
|---------------------------------|--------:|-------------:|-------------:|
| Total return                    | -37.78% |      -39.79% |  **-41.00%** |
| Total fills                     |   4,315 |        4,279 |        4,219 |
| `rejected_buys_no_cash`         |      90 |            0 |            0 |
| `rejected_buys_no_reserve`      |       — |           60 |           61 |
| `rejected_sells_no_inventory`   |   1,058 |        1,132 |        **0** |
| `rejected_sells_no_reserve`     |       — |            — |          175 |
| Total rejections                |   1,148 |        1,192 |          236 |
| Final inventory (BTC)           |0.000058 |     0.000260 |     0.000263 |

### Uptrend result

| Metric                          | Pre-fix | After Step 5 |
|---------------------------------|--------:|-------------:|
| Total return                    | -1.5%(quoted) |     -1.56% |
| `rejected_sells_no_inventory`   |     576 |            0 |
| `rejected_sells_no_reserve`     |       — |          133 |

### Interpretation

- Sell reservation works precisely as intended: zero fill-time sell
  rejections, all 175 unbacked sells caught at placement (vs 1,132 caught
  at fill time pre-fix). The accounting is now strictly correct: every
  fill is fully backed by both cash and inventory.
- The 175 placement-rejections reduced from 1,132 fill-rejections, because
  pre-fix the same handful of unbacked orders were re-tested on every
  bar they touched. This is a 6.5x noise reduction in the diagnostic.
- The strategy total return moved -37.78% → -39.79% → -41.00% across the
  three stages. The 3-percentage-point drift is **almost certainly RNG
  path divergence**, not a real strategy degradation: each stage prevents
  a different set of phantom orders from being touched, and each touch
  consumes an `_rng.random()` call. With the same seed but a different
  sequence of orders, the entire downstream fill path diverges.
  Step 6 (10-seed sweep) will quantify this.
- The strategy genuinely loses ~40% in this window. This contradicts the
  user's expectation of "+5% to +40%". Either the live week was lucky /
  on a different pair, or the strategy is mis-specified for trending
  markets. That is a strategy-tuning question, not an accounting bug.
- Uptrend remained at -1.56% (well within the expected -1.5% to -5% band).
  The original ghost-trade bug is not back.

Tests `test_backtest.py` and `test_invariants.py` still pass.

---

## Checkpoint 6 — 10-seed mini-Monte Carlo (post-Step-5 engine)

### Sideways (`--start 2025-01-01 --end 2026-04-17`)

| seed | total return |
|------|-------------:|
| 1    |      -41.00% |
| 2    |      -44.63% |
| 3    |      -41.62% |
| 4    |      -41.84% |
| 5    |      -40.47% |
| 6    |      -39.88% |
| 7    |      -40.63% |
| 8    |      -39.95% |
| 9    |      -38.96% |
| 10   |      -41.88% |

- **Median**: -40.82%
- **Min**:    -44.63%
- **Max**:    -38.96%
- **Spread**: 5.67 percentage points

### Uptrend (`--start 2024-10-01 --end 2024-12-31`)

| seed | total return |
|------|-------------:|
| 1    |       -1.56% |
| 2    |       -0.69% |
| 3    |       -1.91% |
| 4    |       -1.47% |
| 5    |       -1.56% |
| 6    |       -1.72% |
| 7    |       -1.07% |
| 8    |       -1.38% |
| 9    |       -1.14% |
| 10   |       -1.52% |

- **Median**: -1.49%
- **Min**:    -1.91%
- **Max**:    -0.69%
- **Spread**: 1.22 percentage points

### Interpretation

- Both sweeps are tightly clustered. Sideways spread of 5.7pp and uptrend
  spread of 1.2pp are well below the 60pp "suspicious bimodality" line.
- No regime-switching, no bimodality, no fat-tailed catastrophic seeds.
  The accounting is stable: every seed produces a similar-shape outcome.
- The strategy reliably loses ~41% across all seeds in the 16-month
  sideways/down window, and reliably loses ~1.5% in the Q4-2024 uptrend.
  These are now properties of the strategy, not the accounting.

---

## Final summary

### 1. Root-cause diagnosis

The backtest engine had **two related accounting bugs**, both of which masked
the strategy's true behavior with phantom orders:

1. **Buy-side**: orders were placed without reserving cash, so several open
   buys could collectively claim more cash than existed (max committed/cash
   ratio was 11.08, with 242 bars over-committed). Most fired at fill time
   on different bars, but the pattern violated the live `RiskManager`'s
   `reserve_capital` invariant.
2. **Sell-side (dominant)**: `_build_grid` placed 5 sell orders at startup
   and after every re-center *without checking inventory*. With starting
   inventory of 0, all 5 initial sells were unbacked. These ghost sells
   were then "touched" by every up-bar and rejected at fill time — the
   1,058 sell-rejections in the seed-1 baseline are largely repeated
   re-touches of the same handful of unbacked orders. This is the live
   spot exchange's job (it would refuse the order at placement); the
   backtest didn't simulate it.

### 2. What was changed in `bot/backtest.py`

- **Telemetry (permanent)**: replaced the single `_rejected_fills` counter
  with a structured `_rejection_counts` dict (`buy_no_cash`,
  `sell_no_inventory`, `buy_no_reserve`, `sell_no_reserve`); added a
  per-bar `_trajectory` list capturing cash, inventory, open orders, and
  committed buy capital. Result fields and `summary()` print all four
  rejection counts.
- **Cash reservation**: new `_reserved_cash` field. `_place_order` for
  buys checks `cash - reserved >= cost` and reserves on success;
  `_process_fills` releases on successful fill; re-center clear refunds
  reservations on cancelled buys.
- **Inventory reservation**: new `_reserved_inventory` field, same
  pattern for sells. Mirrors the live spot exchange's "no naked sells"
  behavior.

### 3. What was changed in `scripts/backtest_run.py`

- Added `--dump-trajectory <path>` CLI flag that writes the engine's
  per-bar trajectory to CSV after the run.
- **Bug fix in passing**: `run_single` was not passing `args.seed` to
  `BacktestEngine`, so `--seed` was silently ignored. Now plumbed through.
  (`run_walk_forward` has the same bug; not touched, out of scope.)

### 4. Before-and-after comparison

| Window   | Pre-fix (seed-1, was unseeded) | Post-fix median (10 seeds) |
|----------|-------------------------------:|---------------------------:|
| Sideways |                       -37.78%* |                    -40.82% |
| Uptrend  |                         -1.5%* |                     -1.49% |

\* The pre-fix `--seed 1` run was actually unseeded, so the comparison
   mixes a single random sample against a 10-seed median. The post-fix
   sweep tightens the variance band to ±5pp (sideways) / ±1pp (uptrend),
   so the prior numbers are within plausible RNG paths of the post-fix
   distribution.

### 5. Open questions

- **The strategy itself does not work in this 16-month window.** Median
  -41% across 10 seeds is robust, not a bug. BTC was down 18% over the
  period; the grid keeps buying down, accumulates inventory at higher
  cost basis than the final price, and pays ~70 USDT in fees. The user's
  expectation of "+5% to +40%" was based on the (buggy) live week, not
  on first principles. Worth a follow-up to validate against multiple
  pairs / shorter windows that more closely match the live conditions.
- **`run_walk_forward` does not pass `args.seed` either.** Walk-forward
  results to date are unseeded. Out of scope for this investigation but
  flagged for follow-up.
- **`max_deploy_ratio` cap is now redundant with cash reservation.** The
  initial `_build_grid` checks `used + cost <= cap` before placing; cash
  reservation does the same job (and tighter, since it accounts for
  in-flight reservations from `_on_fill`). Worth simplifying in a
  follow-up — kept here to minimize the diff.

### 6. Recommended next step

Compare the 10-seed sideways result to a simple buy-and-hold of the same
period and against a walk-forward run on the same dates. If the strategy
median underperforms B&H by 20+ pp across all seeds, the strategy
configuration (spacing, levels, recenter threshold, fee assumptions) is
mis-tuned for the BTC/USDT regime since 2025 and needs revisiting. The
backtest engine itself is now telling you the truth — believe it.

The working tree is intentionally left dirty so you can review the diff
to `bot/backtest.py` and `scripts/backtest_run.py` before committing.
The trajectory CSV files (`traj_seed1.csv`, `traj_after_fix.csv`,
`traj_after_step5.csv`) were written to the project root for reference.

