# Coinbase GUARDIAN Quick Reference

## Run Commands

```bash
# Live mode (manages real positions)
uv run python scripts/run_coinbase_guardian.py

# Dry-run mode (detects positions, simulates orders)
uv run python scripts/run_coinbase_guardian.py --dry-run

# Smoke test (read-only API check, no orders)
uv run python scripts/smoke_test_coinbase.py
```

## Process Management (Windows)

```bash
# Check if GUARDIAN is running
wmic process where "name='python.exe'" get ProcessId,CommandLine | grep coinbase

# Kill all GUARDIAN processes (use after testing)
wmic process where "name='python.exe'" get ProcessId,CommandLine | grep coinbase | awk '{print $(NF)}' | while read pid; do taskkill //F //PID $pid; done

# Kill a specific PID
taskkill //F //PID <pid>
```

## State Files

All created in the project root (`guardian/`):

| File | Purpose | Safe to delete? |
|---|---|---|
| `coinbase_state.json` | Active position tracking | Yes (re-adopts on restart) |
| `coinbase_health.json` | Health check heartbeat | Yes |
| `coinbase_journal.json` | Completed trade history | No (historical record) |

Delete state + health files for a clean restart:
```bash
rm coinbase_state.json coinbase_health.json
```

## Currently Managed Instruments

| Code | Name | Tick | Max Loss/Contract |
|---|---|---|---|
| GOL | Nano Gold | $0.10 | $10.00 (100 ticks) |

NOL (oil), SLR (silver), BTC-PERP, ETH-PERP are configured but NOL is commented out.
Edit `config/coinbase_instruments.yaml` to enable/disable instruments.

## Gold Exit Parameters (Research-Informed)

```
TP ceiling:      300 ticks ($30.00) -- distant, ratchet is primary exit
SL initial:      100 ticks ($10.00) -- max loss per contract
Breakeven:       after 50 ticks ($5.00) favorable move
Breakeven buffer: 30 ticks ($3.00) -- covers $2.88 exit fee
Ratchet step:    30 ticks ($3.00) -- each favorable step
Trail ratio:     70% -- locks in 70% of favorable move
TP extension:    on (50%) -- ceiling moves as price approaches
Max ratchets:    15
```

## Product ID Format

Coinbase FCM futures use: `{CONTRACT_CODE}-{DDMMMYY}-{EXCHANGE}`

Examples:
- `GOL-27MAY26-CDE` = Nano Gold, May 27 2026 expiry
- `NOL-20APR26-CDE` = Nano Crude Oil, April 20 2026 expiry
- `SLR-28APR26-CDE` = Nano Silver, April 28 2026 expiry

The contract code prefix (GOL, NOL, SLR) must match instrument config keys.

## Credentials

Set in `.env` under the LIVE TRADING section:
```
COINBASE_API_KEY_NAME=organizations/...
COINBASE_API_KEY_SECRET="-----BEGIN EC PRIVATE KEY-----\n...\n-----END EC PRIVATE KEY-----\n"
```

## Polling Intervals

| Loop | Interval | Purpose |
|---|---|---|
| Price feed | 1 second | Fetch current price, update MFE/MAE |
| Position scan | 30 seconds | Detect new positions, detect closures |
| Order health | 10 seconds | Verify TP/SL orders still exist |
| Heartbeat | 10 seconds | Update health check file |

## Known Quirks

- `get_products(product_type='FUTURE')` returns empty; use `get_product()` with exact product_id
- On Windows, `pkill` may not kill all Python subprocesses; use `taskkill //F //PID`
- After dry-run testing, always delete `coinbase_state.json` before live mode to avoid stale order IDs
