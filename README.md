# GUARDIAN

Automated exit management for discretionary trade entries.

## Overview

GUARDIAN monitors brokerage accounts for manually-entered positions and
automatically attaches exit brackets -- profit targets, stop losses, and
trailing stops -- so the trader can walk away after entry. Exit parameters
are data-driven, derived from historical MFE/MAE (maximum favorable/adverse
excursion) analysis segmented across 16 trade categories.

The system supports two broker backends: Tradier for 0-3 DTE SPY/QQQ options
and Coinbase for FCM nano futures (gold, silver). Both share the same core
design -- async-first Python, Pydantic configuration, atomic JSON persistence,
and mandatory dry-run mode on all order-mutating methods.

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
| Instruments | Nano gold (GOL), nano silver (SLR) |
| Price feed | REST polling with parallel per-product fetches |
| Ratchet stops | Multi-step SL tightening (breakeven, progressive ratchet) |
| TP extension | Push profit target further as price approaches |
| Position detection | Startup reconciliation, mid-run re-scan |
| Order health | Periodic verification of open orders on broker |

### Shared

- Atomic JSON state persistence (write-to-tmp + os.replace) for crash recovery
- Dry-run mode on all order-mutating methods
- Trade journal with completed trade records
- Health check monitoring with heartbeat tracking
- VIX regime detection for volatility-adjusted parameters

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
    position_detector.py     Position discovery + order health
    price_feed.py            REST polling price feed
    event_loop.py            Orchestrator (price -> ratchet pipeline)
scripts/
  run_guardian.py            Tradier entry point
  run_coinbase_guardian.py   Coinbase entry point
  smoke_test_sandbox.py      Tradier sandbox connectivity test
  smoke_test_coinbase.py     Coinbase API connectivity test
config/
  exit_profiles.yaml         Data-driven exit profiles
  coinbase_instruments.yaml  Per-instrument ratchet parameters
deploy/
  guardian.service           Tradier systemd unit
  coinbase_guardian.service  Coinbase systemd unit
  check_health.py            Standalone health checker (stdlib only)
tests/                       680+ tests
docs/                        Project specification, handoff log, deployment guides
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
