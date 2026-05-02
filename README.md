# Crypto Grid Trading Bot

A production-grade crypto grid trading bot for Binance with comprehensive backtesting, risk management, and operational tooling.

**Status:** Functional codebase, strategy not deployed. Backtesting revealed the underlying grid strategy is not viable on Binance majors in the current market regime. See [Findings](#findings) below.

## What this is

A complete spot-grid trading system built from scratch in Python. The bot places a ladder of buy and sell limit orders around a center price; when filled, it places counter-orders to capture the spacing as profit. The system includes:

- **Live trading engine** (`bot/grid.py`, `bot/exchange.py`, `bot/risk.py`) — connects to Binance via `ccxt`, manages grid placement, fill reconciliation, and capital tracking
- **Risk management** (`bot/risk.py`) — dynamic capital deployment, inventory caps, drawdown halt, position unwinding
- **Regime detection** (`bot/regime.py`) — vol-kill and trend filters with hysteresis
- **Multi-pair portfolio support** (`bot/portfolio.py`) — correlation-aware capital allocation across multiple symbols
- **Resilience layer** (`bot/resilience.py`, `bot/rate_limiter.py`) — retry with exponential backoff, circuit breaker, proactive rate limiting
- **WebSocket fill listener** (`bot/websocket.py`) — supplements polling for real-time fill detection
- **Execution ledger** (`bot/ledger.py`) — single source of truth for confirmed fills, with idempotent recording across polling and WebSocket sources
- **Notification system** (`bot/notify.py`) — structured logging with optional Telegram alerts
- **Backtesting framework** (`bot/backtest.py`, `scripts/backtest_run.py`) — event-driven simulator with stochastic fill model, fee-aware accounting, and proper cash/inventory reservation

## Architecture
main.py                    # entry point, poll loop, multi-pair coordinator
config.py                  # all parameters, validation, hot-reload support
bot/
├── exchange.py            # ccxt wrapper with retry, rate limiting, dry-run
├── grid.py                # grid construction, placement, re-centering, fill handling
├── risk.py                # capital, inventory, drawdown, persistence
├── regime.py              # market regime detection (vol + trend filters)
├── ledger.py              # idempotent fill recording
├── portfolio.py           # multi-pair allocation with correlation adjustment
├── unwind.py              # emergency inventory liquidation on drawdown halt
├── websocket.py           # Binance user data stream listener
├── resilience.py          # retry decorator + circuit breaker
├── rate_limiter.py        # sliding-window rate budget tracker
├── notify.py              # logging + Telegram
├── health.py              # atomic health.json writes for monitoring
├── sizing.py              # fee-aware spacing, equity-scaled position sizing
└── backtest.py            # event-driven backtest engine
scripts/
└── backtest_run.py        # CLI runner with OHLCV caching

## Setup

```bash
# Clone and enter
git clone <repo-url>
cd crypto-grid-bot

# Virtual environment
python -m venv .venv
source .venv/bin/activate          # on Windows: .venv\Scripts\activate
pip install -r requirements.txt

# Credentials (create .env in project root)
cat > .env <<EOF
BINANCE_API_KEY=your_key_here
BINANCE_SECRET=your_secret_here
BINANCE_TESTNET=true
TELEGRAM_TOKEN=                    # optional
TELEGRAM_CHAT_ID=                  # optional
EOF
```

**Security note:** API keys should be restricted to spot trading only (not withdrawal, not margin, not futures), and IP-restricted to your VPS if running in production.

## Usage

### Backtest

```bash
python scripts/backtest_run.py \
  --start 2024-04-01 --end 2024-10-01 \
  --equity 500 \
  --seed 1 \
  --max-drawdown 99 \
  --spacing 1.5 \
  --symbol BTC/USDT
```

OHLCV data is cached on disk after first fetch (`data/` directory).

### Live trading

```bash
# Dry-run (no real orders)
python main.py --dry-run

# Live (uses .env credentials, set BINANCE_TESTNET=false for mainnet)
python main.py
```

## Findings

This project began with a working bot and apparently profitable live results (one week, +modest gains). Investigation through proper backtesting revealed several issues, leading to the conclusion that the strategy is not viable as currently configured.

### Bugs found and fixed during investigation

1. **Backtest cash/inventory accounting** (`bot/backtest.py`) — original engine allowed sells without inventory and buys without cash, producing impossible results (+150% returns in uptrending markets where grids should underperform). Fixed by mirroring the live `RiskManager`'s cash/inventory reservation pattern.
2. **Cold-start cost basis** (`main.py`) — pre-existing inventory was being marked at zero cost, inflating peak equity and miscalibrating drawdown halt from startup. Fixed by marking pre-existing inventory at current price.
3. **Capital release double-counting** (`bot/grid.py`) — buy fills were releasing capital twice (once in `record_fill`, once explicitly in caller), causing `capital_deployed` to drift toward zero and disabling the deployable cap. Centralized release in `RiskManager.record_fill`.
4. **RNG seeding broken** (`scripts/backtest_run.py`) — `--seed` flag was silently ignored, making "Monte Carlo" runs actually unseeded variance. Plumbed through.
5. **Ledger synthetic-fill double-count** (`bot/ledger.py`) — when a fill arrived via WebSocket and was later re-snapshotted via polling, the synthetic path could re-record the same amount under a different ID. Fixed by tracking recorded amount across both paths.

See `FIXES_APPLIED.md` and `INVESTIGATION_LOG.md` for the full diagnostic process.

### Strategy validation results

After fixing the backtest engine, ran Monte Carlo sweeps across two market regimes and four pairs:

**Window 1: April-October 2024 (BTC -14.5%, choppy downtrend)**

| Pair      | Best spacing | Return | Worst DD |
|-----------|--------------|--------|----------|
| BTC/USDT  | 1.5%         | +2.6%  | 12%      |
| ETH/USDT  | 2.0%         | -1.3%  | 15%      |
| SOL/USDT  | 2.0%         | +5.5%  | 36%      |
| DOGE/USDT | 2.5%         | -15.2% | 28%      |

**Window 2: January 2025 - April 2026 (BTC -18%, slow grind)**

| Pair      | Best spacing | Return | Worst DD |
|-----------|--------------|--------|----------|
| BTC/USDT  | 2.5%         | -1.7%  | 15%      |
| ETH/USDT  | 2.0%         | +2.7%  | 31%      |
| SOL/USDT  | 2.5%         | -7.5%  | 32%      |
| DOGE/USDT | 2.5%         | -43.5% | 63%      |

**Conclusion:** No pair × spacing combination produces consistently positive returns across both windows. The strategy generates positive *alpha* (outperforms buy-and-hold) but the absolute returns are net-negative across regimes. Grid strategies on Binance majors at retail capital scale do not appear viable in the current market regime.

The original "successful" live week was a small-sample artifact, partially explained by the cold-start cost-basis bug that inflated apparent realized PnL on the first sells of pre-existing inventory.

## What works in the codebase

Even though the strategy didn't deploy, the engineering substrate is solid and reusable:

- **Production-quality risk management** — the `RiskManager` correctly tracks capital deployment, inventory cost basis, and drawdown across restarts via persistent state.
- **Concurrency-safe fill handling** — the WebSocket fill path and polling sync path both route through the same locked code with idempotent ledger recording, no race conditions.
- **Fail-safe defaults** — circuit breaker on exchange errors, drawdown halt, inventory unwind on critical failures, atomic state file writes.
- **Operational telemetry** — `health.json` is written every poll cycle for external monitoring, structured JSON logs for analysis, optional Telegram for alerts.
- **Honest backtesting framework** — the (now-fixed) backtest engine simulates real cash and inventory constraints. Many backtest libraries don't.

The codebase could be repurposed for any limit-order-based strategy on Binance — the trading infrastructure is largely strategy-agnostic.

## Lessons learned

1. **Live results on small samples lie.** A week of profitable live trading meant nothing. Multi-window Monte Carlo with proper accounting is the only honest test.
2. **Backtest accounting matters more than backtest sophistication.** Three lines of cash-reservation logic moved the result from +138% to -40% on the same data.
3. **RNG seeding is load-bearing.** Without it, "200-seed Monte Carlo" is just 200 random samples of the same distribution.
4. **Strategy alpha and absolute return are different things.** Beating buy-and-hold by 30 percentage points while losing 11% nominally is not deployable.
5. **Discipline to not deploy is harder than building.** The honest negative result is the right outcome here, but the temptation to add complexity until something looks good is real.

## License

MIT

## Acknowledgements

Built as a personal learning project. The investigation methodology was iteratively developed through pair work with Claude (Anthropic).