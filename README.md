# GUARDIAN

Automated exit management for discretionary trade entries.

## Overview

GUARDIAN monitors brokerage accounts for manually-entered positions and
automatically attaches exit brackets -- profit targets, stop losses, and
trailing or ratcheting stops -- so the trader can walk away after entry.
Two broker backends are supported: Tradier for 0-3 DTE SPY/QQQ options and
Coinbase for FCM nano futures. Both share the same foundations: async-first
Python (httpx, websockets), Pydantic configuration, atomic JSON state
persistence, dry-run mode on every order-mutating call, and data-driven
exits derived from historical MFE/MAE analysis across 16 trade categories.

## Features

### Tradier (options)

| Capability | Detail |
|---|---|
| Fill detection | WebSocket account event stream |
| Exit brackets | OCO orders (profit target + stop loss) |
| Exit profiles | 16 data-driven categories from MFE/MAE analysis |
| Trailing stops | Cancel OCO, place ratcheting stop on activation |
| Price tracking | MFE/MAE via REST polling or WebSocket streaming |
| EOD flatten | Close all positions at 15:50 ET |
| VPS deployment | systemd service on Linux server (sandbox mode) |

### Coinbase (FCM futures)

| Capability | Detail |
|---|---|
| Instruments | Nano gold (GOL), nano silver (SLR), nano bitcoin (BIP). Nano crude (NOL) is available in the YAML, commented out by default. |
| Price feed | REST polling with parallel per-product fetches; product-book endpoint for accurate bid/ask on FCM |
| Ratchet soft stop | Client-side market stop ratchets in memory as price advances; fires via market order with verified-flat journal attribution |
| Disaster stop (Phase 3) | Static wide broker stop-limit, placed once at adoption and never trailed; decoupled from the ratcheting soft stop |
| TP scale-out ladder | Optional multi-rung take-profit ladder that replaces the legacy single-TP extension; rung quantities must sum to 1.0 |
| Startup reconciliation | Interactive pre-flight menu confirms every managed position matches broker truth; per-scan divergence detection halts management on any bracket whose state drifts mid-session |
| Tick logger + regime tagger | Passive JSONL capture of price ticks with ATR-bucketed regime tags for post-run analysis |
| CLI overrides | `--only`, `--skip`, `--disable-ladder`, `--no-tick-log`, `--dry-run` select or suppress behaviors per run |
| Order health | Periodic verification of open orders on broker |

### Shared

- Atomic JSON state persistence (write-to-tmp + os.replace) for crash recovery
- Dry-run mode on all order-mutating methods
- Trade journal with completed trade records
- Health check monitoring with heartbeat tracking
- Startup reconciliation as a hard safety gate before the event loop starts
- Mid-session divergence detection on every scan
- VIX regime detection for volatility-adjusted parameters (Tradier)

## Safety architecture

GUARDIAN treats "manage only what the broker confirms" as a hard precondition.
Safety is enforced in two layers:

1. **Startup reconciliation (S1a).** Before the event loop begins, the Coinbase
   startup flow reads broker truth for each managed instrument and walks the
   operator through an interactive menu. Every active bracket must satisfy
   `broker_side == bracket.side AND broker_qty >= managed_quantity` before the
   loop is allowed to start. A non-TTY startup (no interactive terminal) that
   detects any divergence aborts rather than guessing.
2. **Per-scan divergence detection (S3).** While running, every position scan
   re-checks managed brackets against broker truth. Any mismatch transitions
   the bracket to `status="diverged"` and halts further management on it,
   without removing it from the tracker. The bracket stays in the journal,
   no automated action is taken, and the operator is alerted.

An optional `on_position_diverged` hook is exposed on both the startup
reconciler and the position detector. The hook passes the diverged bracket
and the observed broker snapshot, making it easy to plug in future alerting
integrations (Slack, email, SMS) without touching the core safety logic.

## Architecture

```
                       +------------------+
                       |  Brokerage APIs  |
                       |  (Tradier / CB)  |
                       +--------+---------+
                                |
              +-----------------+-----------------+
              |                                   |
    +---------v----------+           +------------v-----------+
    |   Tradier module   |           |   Coinbase module      |
    |                    |           |                        |
    |  AccountMonitor    |           |  CoinbaseEventLoop     |
    |  ExitManager       |           |  RatchetManager        |
    |  TrailingStopMgr   |           |  PositionDetector      |
    |  PriceMonitor      |           |  CoinbasePriceFeed     |
    |                    |           |  TickLogger            |
    |                    |           |  RegimeTagger          |
    |                    |           |  TPLadder              |
    |                    |           |  StartupReconciler     |
    +---------+----------+           +------------+-----------+
              |                                   |
              +-----------------+-----------------+
                                |
                    +-----------v-----------+
                    |   Shared services     |
                    |                       |
                    |  PositionTracker      |
                    |  HealthCheck          |
                    |  TradeLogger          |
                    |  Config (Pydantic)    |
                    +-----------------------+
```

**Design decisions:**

- **Async-first.** All I/O uses httpx and websockets. Nothing blocks the event loop.
- **Protocol interfaces.** `PriceSource` is a Protocol, enabling structural typing and easy test doubles.
- **Data + behavior separation.** `ExitBracket` / `RatchetBracket` are mutable dataclasses; managers hold the logic.
- **Three-layer config.** Environment variables > `.env` file > YAML profiles > defaults, via pydantic-settings.
- **Reconcile before act.** GUARDIAN never silently manages a divergent position. If broker truth contradicts local state, the system stops acting on that bracket rather than guessing.

## Quick start

### Prerequisites

- Python 3.12+
- [uv](https://docs.astral.sh/uv/) package manager

### Install

```bash
uv sync
```

### Configure

```bash
cp .env.template .env
# Edit .env with brokerage credentials
```

### Run

```bash
# Tradier -- sandbox (paper trading)
uv run python scripts/run_guardian.py --sandbox

# Tradier -- dry-run (log only, no orders)
uv run python scripts/run_guardian.py --sandbox --dry-run

# Tradier -- live
uv run python scripts/run_guardian.py

# Coinbase -- live
uv run python scripts/run_coinbase_guardian.py

# Coinbase -- dry-run
uv run python scripts/run_coinbase_guardian.py --dry-run

# Coinbase -- manage only GOL, skip the TP ladder for this session
uv run python scripts/run_coinbase_guardian.py --only GOL --disable-ladder
```

## Configuration

| Priority | Source | Example |
|---|---|---|
| 1 (highest) | Environment variables | `TRADIER_API_TOKEN=...` |
| 2 | `.env` file | Same keys as above |
| 3 | YAML profiles | `config/exit_profiles.yaml` |
| 4 (lowest) | Pydantic defaults | Defined in `guardian/config.py` |

**Key configuration files:**

| File | Purpose |
|---|---|
| `.env` | API credentials, sandbox toggle, paths |
| `config/exit_profiles.yaml` | Data-driven exit parameters per trade category |
| `config/coinbase_instruments.yaml` | Per-instrument ratchet parameters for futures |
| `config/coinbase_config.yaml` | Coinbase runtime config; `tick_logger` section controls passive JSONL tick capture |

**Coinbase per-instrument YAML fields:**

| Field | Type | Purpose |
|---|---|---|
| `ratchet.tp_ladder` | list of `{ticks, qty_pct}` | Scale-out take-profit ladder; `qty_pct` values must sum to 1.0 |
| `ratchet.disaster_stop_multiplier` | float (>= 1.0) | Broker disaster stop distance = `default_sl_ticks * multiplier` |
| `regime.atr_pct_thresholds` | `[float, float]` | Per-instrument regime bucket overrides (low/med/high) |
| `long_term_hold` | int (>= 0) | Contracts to leave unmanaged at adoption |

**CLI overrides (Coinbase):**

- `--only KEYS` -- manage only listed instruments this session
- `--skip KEYS` -- exclude listed instruments this session (mutually exclusive with `--only`)
- `--disable-ladder [KEYS]` -- disable TP ladder for all instruments (bare) or specific ones (comma list)
- `--no-tick-log` -- disable the Phase 1 tick logger for this run
- `--dry-run` -- log only, no orders placed

## Testing

```bash
# Unit tests only (default, no credentials needed)
uv run pytest

# Integration tests (requires .env with sandbox credentials)
uv run pytest -m integration -v

# All tests (unit + integration)
uv run pytest -m "" -v

# Specific module
uv run pytest tests/test_exit_manager.py -v

# Coverage report
uv run pytest --cov=guardian --cov-report=term-missing

# Lint
uv run ruff check guardian/

# Type check
uv run mypy guardian/
```

The test suite uses pytest-asyncio for async tests, respx for httpx mocking,
and a real WebSocket server (`MockWSServer`) for account monitor tests.

## Deployment

Both services run as systemd units on a Linux server. See
[docs/VPS_DEPLOYMENT.md](docs/VPS_DEPLOYMENT.md) for the full deployment guide.

| Service | Unit file | Mode |
|---|---|---|
| Tradier GUARDIAN | `deploy/guardian.service` | Sandbox |
| Coinbase GUARDIAN | `deploy/coinbase_guardian.service` | Live |

A standalone health checker (`deploy/check_health.py`) uses only the standard
library and returns exit code 0/1 for monitoring integration.

## Project structure

```
guardian/
  config.py                  Configuration models (Pydantic)
  tradier_client.py          Tradier REST API client
  account_monitor.py         WebSocket fill event listener
  exit_manager.py            Exit bracket calculation + OCO submission
  exit_profile_manager.py    Data-driven exit profiles (16 categories)
  position_tracker.py        Active position state + crash recovery
  price_monitor.py           MFE/MAE real-time tracking
  price_source.py            PriceSource protocol
  rest_price_source.py       REST polling backend
  ws_price_source.py         WebSocket streaming backend
  trailing_stop_manager.py   Trailing stop activation + ratcheting
  trade_logger.py            Trade journal + TradesViz CSV export
  trade_classifier.py        16-category trade classification
  mfe_mae_analyzer.py        Historical MFE/MAE analysis engine
  tradesviz_importer.py      TradesViz CSV import and merge
  vix_monitor.py             VIX regime detection
  market_hours.py            Market hours + EOD flatten logic
  health_check.py            System health monitoring
  alerts.py                  Notification system
  coinbase/
    config.py                Coinbase API + instrument config
    models.py                RatchetBracket, CompletedFuturesTrade
    client.py                Coinbase Advanced Trade API wrapper
    position_tracker.py      Atomic state persistence
    ratchet_manager.py       Ratchet evaluate/dispatch logic
    position_detector.py     Position discovery + per-scan divergence detection
    price_feed.py            REST polling price feed
    event_loop.py            Orchestrator (price -> ratchet pipeline)
    tick_logger.py           Passive JSONL capture of price ticks
    regime_tagger.py         ATR-bucketed regime tagging per tick
    tp_ladder.py             Multi-rung take-profit scale-out
    startup_reconciler.py    Broker-truth reconciliation before event loop
    startup_menu.py          Interactive pre-flight confirmation menu
    startup_flow.py          Startup orchestration (menu + reconciler)
    cli_overrides.py         --only / --skip / --disable-ladder plumbing
scripts/
  run_guardian.py                   Tradier entry point
  run_coinbase_guardian.py          Coinbase entry point
  smoke_test_sandbox.py             Tradier sandbox connectivity test
  smoke_test_coinbase.py            Coinbase API connectivity test
  model_ratchet_params.py           Historical ratchet parameter sweep
  validate_regime_tagger_phase1_6.py Regime tagger calibration validation
  generate_trade_report.py          Trade report builder
  migrate_journal_to_jsonl.py       Journal format migration utility
config/
  exit_profiles.yaml         Data-driven exit profiles
  coinbase_instruments.yaml  Per-instrument ratchet parameters
  coinbase_config.yaml       Coinbase runtime + tick_logger config
  guardian_config.yaml       Tradier runtime config
deploy/
  guardian.service           Tradier systemd unit
  coinbase_guardian.service  Coinbase systemd unit
  check_health.py            Standalone health checker (stdlib only)
  guardian-logrotate         logrotate rules for journald output
tests/                       1050+ tests
docs/                        Project specification, deployment guide, risk register
```

## Risk disclaimer

**WARNING: This software places real orders with real money on supported brokerages.**

- This is not financial advice. The authors are not financial advisors.
- This software is in active development and may contain bugs that result in
  unexpected order behavior.
- The user assumes all responsibility for any trades placed by this system.
- There is no warranty of any kind, express or implied.
- Always test with sandbox or paper trading before using real funds.
- Start with small position sizes until you have verified correct behavior
  in your specific brokerage environment.
- Exit parameters are derived from historical analysis of past trades and
  may not suit your strategy, risk tolerance, or market conditions.

## License

AGPL-3.0-or-later. See LICENSE.
