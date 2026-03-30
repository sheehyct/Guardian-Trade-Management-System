# GUARDIAN: Adaptive Exit Management System
## Project Specification v2.1 (Consolidated)

**Project Codename:** GUARDIAN (Guided Automated Risk & Discipline Integration for Active Navigation)
**Priority:** HIGHEST
**Date:** February 26, 2026
**Status:** GREEN LIGHT -- Phase 1 substantially complete, Phase 0 in progress
**Spec Version:** 2.1 -- Consolidated from v1.0 (Feb 21) and v2.0 (Feb 25)

---

## 1. Executive Summary

### The Problem
The trader has a demonstrated edge in discretionary entries, with a positive PnL/Vol ratio and winners that significantly exceed losers despite a sub-50% win rate. However, catastrophic exit failures have repeatedly erased gains, driven by:

- **Survivorship bias on exits**: Holding winners too long because "this pattern looks like one that ran 200%"
- **Real-life interruptions**: Demonstrated edge in entries but exit discipline challenges due to cognitive load and real-life demands
- **Psychology under fatigue**: Decision fatigue affecting exit quality, leading to letting losers run and cutting winners short

### The Vision
GUARDIAN is not simply an automated bracket order system -- it is a **closed-loop adaptive exit management platform** that learns from every trade to optimize future exit parameters. The core innovation is connecting MFE/MAE (Maximum Favorable Excursion / Maximum Adverse Excursion) historical analysis directly to live exit parameter adjustment, segmented by asset class, price range, and market conditions.

No existing commercial product or open-source project closes this loop. Trading journals (TradesViz, Tradervue, TraderSync) calculate MFE/MAE and display scatter plots. Exit management tools (Trade Unafraid, Option Alpha) execute pre-configured rules. GUARDIAN bridges the gap: **historical excursion data feeds forward into dynamically-tuned exit brackets.**

### The Architecture in Three Sentences
1. A Python service monitors the trader's brokerage account via WebSocket, detects manually-entered fills, and automatically attaches exit brackets.
2. Every trade is logged with full MFE/MAE data captured from real-time price streaming during the position hold.
3. An analysis engine segments historical trades, identifies where money is being left on the table or where stops are too wide/tight, and suggests (or auto-applies with approval) updated exit parameters per asset category.

### Key Principle
**The trader never touches the exit.** Once a trade is entered, GUARDIAN owns it. The trader can walk away, handle real-life demands, or step away from the screen -- the system closes the position mechanically, using parameters that improve with every trade.

---

## 2. Competitive Landscape & Differentiation

### 2.1 Existing Exit Management Tools

#### Trade Unafraid (tradeunafraid.com)
The closest commercial competitor. Built by Lee Grey (Grey Matter LLC), available since May 2021, Tradier-exclusive.

**What it does well:**
- **Ratchet Brackets**: Dynamic brackets that adapt as price moves -- partial profit taking with automatic stop ratcheting
- **Underlying-based option exits**: Manages option positions based on stock price movement, not option bid/ask
- **Order working**: Automatically adjusts limit prices between bid and ask
- **Soft Orders**: Logic-only orders invisible to the exchange, preventing stop-hunting
- **Candle trailing**: Stop moves up with candle lows on configurable timeframes
- **STRAT pattern support**: Can set up 2-2, 3-1-2, 2-1-2 pattern detection on intraday candles
- **Dedicated server per user**: Each user gets a New York-based server

**What it does NOT do (GUARDIAN's differentiation):**
- No MFE/MAE historical analysis of any kind
- No data-driven exit parameter optimization
- No asset-class-specific exit profiles
- No closed-loop feedback from completed trades to future exit parameters
- Requires trades to flow through its Trade Plan system -- does NOT passively detect fills
- Estimated $100-200/month subscription cost

#### Other Competitors
- **Option Alpha**: Monitors positions every minute. Only sees positions opened within its own platform.
- **TradersPost ($49-299/month)**: Webhook-to-broker middleware. Signal-first; does NOT detect manual entries.
- **NinjaTrader ATM**: Gold standard for futures. ATM strategies must be selected BEFORE entry, cannot be edited mid-trade, runs client-side only.

### 2.2 MFE/MAE Analysis Tools (Display Only -- No Feedback Loop)

| Tool | MFE/MAE Capability | Closes the Loop? |
|------|-------------------|-----------------|
| TradesViz (Platinum) | 5-second interval MFE/MAE, "Best Exit" simulation | **No** -- display only |
| Tradervue (Silver/Gold) | Position and Price MFE/MAE, scatter plots | **No** -- display only |
| VectorBT Pro | Native `plot_mae_returns()`, expanding trade metrics | **No** -- backtesting only |
| NinjaTrader | Average MAE/MFE in Strategy Analyzer (accuracy issues reported) | **No** -- strategy analysis only |

**The gap GUARDIAN fills:** Every tool above generates the insight ("your MFE is 35% but you're exiting at 20%"). None of them feed that insight back into a live exit management system.

### 2.3 GUARDIAN's Four Differentiators (Ranked)

1. **Closed-loop MFE/MAE adaptive exits** (PRIMARY -- no competitor has this)
2. **Entry-method agnosticism** -- detects fills regardless of how entered
3. **Asset-class-specific exit profiles** -- different brackets calibrated from historical data
4. **AI-assisted optimization** -- Claude integration for pattern recognition across trade history

---

## 3. Architecture Overview

### 3.1 System Flow

```
[Trader] --> Identifies setup on chart (STRAT analysis, TradingView)
    |
[Trader] --> Enters trade via TradingView connected to Tradier
    |
[Tradier] --> Fills the order
    |
[WebSocket] --> GUARDIAN receives fill notification (<2 seconds)
    |
[GUARDIAN] --> Classifies trade (asset type, price bucket)
    |
[GUARDIAN] --> Looks up exit profile for this category from adaptive config
    |
[GUARDIAN] --> Submits OCO bracket exit orders with category-specific parameters:
              * Profit target (limit sell) -- calibrated from historical MFE
              * Stop loss (stop order) -- calibrated from historical MAE
              * Optional: trailing stop activation threshold
    |
[Price Stream] --> GUARDIAN tracks real-time price for MFE/MAE recording
    |
[Tradier] --> First exit condition hit --> executes exit, cancels other leg
    |
[GUARDIAN] --> Records: entry, exit, PnL, exit reason, full MFE/MAE data
    |
[Analysis Engine] --> Periodically recomputes optimal parameters per category
    |
[GUARDIAN Config] --> Updated exit profiles (with trader approval or auto-apply)
```

### 3.2 Critical Design Requirement
**GUARDIAN must be running BEFORE the trader enters any trade.** The service starts at or before market open and runs continuously.

### 3.3 System Components

```
GUARDIAN/
+-- guardian/
|   +-- __init__.py
|   +-- config.py                  # Pydantic config with env var auto-loading    [DONE]
|   +-- tradier_client.py          # Async Tradier REST client with retry         [DONE]
|   +-- account_monitor.py         # WebSocket fill listener + EOD scheduler      [DONE]
|   +-- exit_manager.py            # Exit rule engine + OCO + flatten_all         [DONE]
|   +-- position_tracker.py        # Position state + atomic JSON persistence     [DONE]
|   +-- market_hours.py            # NYSE calendar, holidays, flatten time calc   [DONE]
|   +-- trade_logger.py            # Trade journal with CSV export                [DONE]
|   +-- alerts.py                  # AlertProvider protocol + console stub        [DONE]
|   +-- trade_classifier.py        # Asset type + price bucket classification     [TODO Phase 0]
|   +-- tradesviz_importer.py      # TradesViz CSV import & field mapping         [TODO Phase 0]
|   +-- mfe_mae_analyzer.py        # Statistical analysis engine                  [TODO Phase 0]
|   +-- exit_profile_manager.py    # Asset-class-specific exit profile CRUD       [TODO Phase 0]
|   +-- price_monitor.py           # Real-time price streaming for MFE/MAE        [TODO Phase 2]
|   +-- suggestion_engine.py       # Parameter adjustment suggestions             [TODO Phase 3]
+-- tests/                         # 104 unit tests, 12 integration tests         [DONE]
+-- tests/integration/             # Sandbox integration tests                    [DONE]
+-- scripts/
|   +-- run_guardian.py            # Main entry point                             [DONE]
|   +-- smoke_test_sandbox.py      # Sandbox connectivity smoke test              [DONE]
+-- config/
|   +-- guardian_config.yaml       # Base configuration                           [DONE]
|   +-- exit_profiles.yaml         # Per-category exit parameters                 [TODO Phase 0]
+-- docs/
|   +-- tradesviz/                 # TradesViz CSV exports                        [AVAILABLE]
+-- pyproject.toml                                                                [DONE]
```

---

## 4. Broker Infrastructure: Tradier

### Why Tradier
- **TradingView integration**: Direct execution from charts (trader's existing workflow)
- **WebSocket account streaming**: Real-time fill notifications
- **WebSocket market data streaming**: Real-time price feeds for MFE/MAE tracking
- **Full REST API**: Order placement, modification, cancellation
- **OCO bracket orders**: Native one-cancels-other exit brackets
- **Options support**: Full options chain API with Greeks (via ORATS)
- **$10/month Pro plan**: Commission-free equities and equity/ETF options
- **Paper trading sandbox**: For testing (delayed data)
- **MCP server available**: Claude Code integration for development workflow

### Account Setup (DONE)
1. ~~Open Tradier Pro account~~ DONE
2. ~~Apply for Options Level 2~~ DONE (Schwab Level 1: long calls/puts only)
3. ~~Connect Tradier to TradingView~~ DONE
4. ~~Generate API tokens (Production + Sandbox)~~ DONE

### API Endpoints Used

Refer to `~/.claude/skills/tradier-api/` for comprehensive endpoint reference. Key endpoints:

- **Account streaming**: `POST /v1/accounts/events/session` + `wss://ws.tradier.com/v1/accounts/events`
- **Market streaming**: `POST /v1/markets/events/session` + `wss://ws.tradier.com/v1/markets/events`
- **OCO bracket**: `POST /v1/accounts/{id}/orders` with indexed keys (`duration[0]`, `type[0]`, etc.)
- **Positions/Orders**: `GET /v1/accounts/{id}/positions`, `GET /v1/accounts/{id}/orders`

### Known Tradier Quirks (Discovered in GUARDIAN-0/1)
- OCO POST response only returns parent order ID -- must follow up with GET for leg IDs
- `"leg"` key is singular (not `"legs"`)
- Positions API returns `{"positions": "null"}` (the string) when empty
- Single items wrapped in dict, multiple in list -- always normalize
- WebSocket sessions expire after 5 min idle
- Sandbox token lacks `scope-stream` for market events (only account events)
- `websockets` v16 removed `.open` property

---

## 5. Trade Classification System

### 5.1 Purpose
Different asset classes and price ranges exhibit fundamentally different MFE/MAE distributions. A $2 option on a $50 stock behaves differently from a $15 option on a $500 stock. Index ETF options (SPY, QQQ) behave differently from individual equity options.

### 5.2 Classification Dimensions

#### Asset Type
| Category | Examples | Characteristics |
|----------|----------|----------------|
| `index_etf_call` | SPY calls, QQQ calls, IWM calls | High liquidity, tighter spreads |
| `index_etf_put` | SPY puts, QQQ puts | Often used as hedges, different MFE distribution |
| `equity_high_price` | NVDA, AMZN, GOOG (underlying > $400) | Higher dollar moves, larger premiums |
| `equity_mid_price` | AAPL, META, MSFT ($100-$400) | Moderate volatility |
| `equity_low_price` | Stocks under $100 | Smaller moves |
| `equity_shares` | Any stock position (non-options) | Different exit logic |

#### Price Bucket (Option Premium)
| Bucket | Premium Range | Notes |
|--------|--------------|-------|
| `cheap` | < $2.00 | High leverage, can move 50-100% quickly |
| `moderate` | $2.00 - $8.00 | Most common range for ATM/slightly OTM |
| `expensive` | > $8.00 | Deep ITM or high-priced underlyings |

### 5.3 Index ETF Symbols
`SPY`, `QQQ`, `IWM`, `DIA`, `SPX`, `NDX`, `RUT`

---

## 6. Exit Profiles & Adaptive Parameters

### 6.1 Exit Profile Structure

Each trade category maps to an exit profile:

```yaml
# exit_profiles.yaml
profiles:
  default:
    profit_target_pct: 0.20
    stop_loss_pct: 0.10
    trailing_stop_enabled: false
    max_hold_minutes: null
    eod_flatten: false          # Default OFF (user must opt in)
    eod_flatten_time: "15:50"   # Auto-adjusts for half-days
    sample_size: 0
    source: "manual"

  index_etf_call:
    # Will be overwritten by Phase 0 bootstrap analysis
    profit_target_pct: 0.20
    stop_loss_pct: 0.10
    sample_size: 0
    source: "manual"
```

### 6.2 Profile Lookup with Fallback

Lookup chain: exact match (asset_type + price_bucket) --> asset_type only --> default.

---

## 7. MFE/MAE Data Collection & Analysis

### 7.0 Historical Data: TradesViz Premium

The trader has **~796 trades with PnL data** exported from TradesViz Premium. This bootstraps the analysis engine before GUARDIAN goes live.

**Available in current CSV export (Feb 26, 2026):**
- Trade-level: symbol, underlying, asset_type, open/close price, gross/net PnL, quantity, duration
- Execution-level: individual fills with price, quantity, side, spread_id

**NOT in current export (requires dashboard "Excel" export with MFE/MAE columns visible):**
- MFE/MAE dollar and percent values
- Time-to-MFE/MAE
- "Best Exit" simulation data

**Bootstrap workflow:**
```
[TradesViz] --> Export trades CSV (DONE) + dashboard MFE/MAE export (PENDING)
    |
[TradesVizImporter] --> Parse, classify each trade
    |
[MFEMAEAnalyzer] --> Compute optimal parameters per category
    |
[exit_profiles.yaml] --> Generated with data-backed defaults
    |
[GUARDIAN Phase 1] --> Launches with INFORMED parameters
```

### 7.1 Live Data Collection (Phase 2+)

While a position is active, GUARDIAN streams real-time prices and continuously updates MFE/MAE. This supplements TradesViz data with:

1. **Exit reason attribution**: GUARDIAN knows target vs stop vs flatten vs manual
2. **Tick-level MFE/MAE**: Higher resolution than TradesViz's 5-second intervals
3. **Underlying price tracking**: Track SPY price while holding a SPY call

### 7.2 MFE/MAE Statistical Analysis

Core analysis per trade category (minimum 30 trades):

- **MFE distribution** (median, P25, P75) -- calibrates profit targets
- **MAE distribution of winners** (P90, P95) -- calibrates stop losses
- **ETD analysis** (End Trade Drawdown: MFE - exit price) -- identifies trailing stop benefit
- **Time-to-MFE** -- calibrates time-based exits
- **Suggested profit target**: weighted blend of median and P75 MFE
- **Suggested stop loss**: P90 of winner MAE + 10% buffer

### 7.3 Suggestion Presentation

1. **Console/log output** (Phase 2): Print at end of trading day
2. **YAML diff** (Phase 2): Show proposed changes to exit_profiles.yaml
3. **Claude analysis** (Phase 3): Natural language analysis with recommendations
4. **Auto-apply with approval** (Phase 4): Propose changes, trader confirms

---

## 8. Options Trading Context

GUARDIAN manages exits for 0DTE-3DTE SPY/QQQ options. Key constraints:

- **Schwab Level 1**: Long calls/puts only (no spreads, no naked positions)
- **Position sizes**: $200-500 per trade
- **Time decay**: Options lose value rapidly. EOD flatten at 15:50 ET is critical.
- **Fill events**: Tradier reports fills with `avg_fill_price` (cost basis for exit calc)
- **Exit math**: profit_target = entry * (1 + pct), stop_loss = entry * (1 - pct)

---

## 9. Development Phases

### Phase 0: Bootstrap from TradesViz (IN PROGRESS)
**Goal:** Generate data-driven exit profiles from existing trade history BEFORE going live.

**Status:** CSV exports available (796 trades, 2613 executions). MFE/MAE columns require separate dashboard export.

**Deliverables:**
- [x] Export full trade history from TradesViz Premium (trades + executions CSV)
- [ ] Export dashboard data with MFE/MAE columns visible (PENDING user action)
- [ ] Document actual CSV column names and data types
- [ ] `TradesVizImporter` -- Parse CSV, map to internal schema
- [ ] `TradeClassifier` -- Classify by asset type + price bucket
- [ ] `MFEMAEAnalyzer` -- Core statistical engine (requires MFE/MAE data)
- [ ] Run analyzer, generate per-category reports
- [ ] Generate `exit_profiles.yaml` with data-backed parameters
- [ ] Validate with VectorBT Pro scatter plots (optional)
- [ ] Review generated profiles -- trader approves before Phase 1 deployment

### Phase 1: Foundation -- "Stop Me From Losing Money" (SUBSTANTIALLY COMPLETE)
**Goal:** Working prototype that detects fills and submits exit brackets in sandbox mode.

**Deliverables:**
- [x] Tradier account setup (Pro plan + API tokens)
- [x] TradingView <-> Tradier connection verified
- [x] `TradierClient` -- REST wrapper with retry + dry-run
- [x] `AccountMonitor` -- WebSocket listener with reconnection + EOD scheduler
- [x] `ExitManager` -- Percentage-based exits (OCO) + flatten_all (2-phase cancel/sell)
- [x] `PositionTracker` -- State management with atomic JSON persistence
- [x] `TradeLogger` -- JSON trade journal + TradesViz CSV export
- [x] `market_hours.py` -- NYSE calendar (holidays/half-days through 2027), flatten time computation
- [x] Integration tests: 12 sandbox integration tests (REST, WebSocket, OCO format)
- [x] Dry-run mode for confidence building
- [x] 104 unit tests passing, 0 failures
- [ ] `ExitProfileManager` -- Load bootstrapped profiles, fallback chain (blocked on Phase 0)
- [ ] Category-aware bracket submission (blocked on Phase 0)

**Exit Parameters (Phase 1 -- current defaults):**
- Default: 20% profit target, 10% stop loss
- EOD flatten: OFF by default (user opt-in, prevents late-day scalping interference)
- Half-day auto-adjustment: preserves offset from close (15:50 -> 12:50 on half-days)
- Emergency flatten on late start: fires immediately if bot starts after flatten time
- No trailing stops (deferred to Phase 3)

**Key Design Decisions Made:**
- No `pandas_market_calendars` -- hardcoded NYSE holiday table avoids pulling in pandas+numpy
- `create_task` + `try/finally` instead of `TaskGroup` for clean shutdown control
- Two-phase flatten: cancel errors do NOT prevent market sell
- OCO POST then GET: POST returns parent ID only, GET retrieves leg IDs

### Phase 2: Live Data Collection & Hardening (NOT STARTED)
**Goal:** Production-ready reliability. Begin collecting GUARDIAN's own MFE/MAE data.

**Deliverables:**
- [ ] `PriceMonitor` -- Real-time price streaming for active positions
- [ ] MFE/MAE recording on every tick during position hold
- [ ] Full `CompletedTrade` records with MFE/MAE, timing, classification, exit reason
- [ ] Comprehensive error handling and reconnection logic
- [ ] Startup position scan for unmanaged positions (attach brackets interactively)
- [x] EOD flatten logic (DONE -- moved up from original Phase 2)
- [x] Market calendar awareness (DONE -- implemented without external dependency)
- [ ] State persistence and crash recovery testing
- [ ] Alert system (console notifications)
- [ ] Live testing with minimum position sizes ($50-100 trades)
- [ ] Merged data pipeline: GUARDIAN live data + TradesViz historical data
- [ ] Cross-validation: compare GUARDIAN tick-level MFE/MAE against TradesViz 5-second data

### Phase 3: Adaptive Refinement & Advanced Exits (NOT STARTED)
**Goal:** Close the loop fully -- automated re-analysis, suggestion generation, trailing stops calibrated from data.

**Deliverables:**
- [ ] `SuggestionEngine` -- Automated parameter recommendations with reasoning
- [ ] Exit profile diff visualization (current vs. suggested)
- [ ] Scheduled re-analysis (weekly or after N new trades)
- [ ] Trailing stop implementation calibrated from MFE/ETD analysis
- [ ] Time-based stops calibrated from time-to-MFE analysis
- [ ] VectorBT Pro deep analysis integration
- [ ] Jupyter notebook templates for manual deep-dive
- [ ] AI-assisted analysis via Claude export
- [ ] Manual approval workflow: review suggestions -> approve -> update profiles
- [ ] Configurable presets (conservative, moderate, aggressive)

### Phase 4: Full Automation & VPS Deployment (NOT STARTED)
**Goal:** Always-on system running on VPS with auto-start, health monitoring.

**Deliverables:**
- [ ] VPS deployment (US East Coast Linux)
- [ ] Auto-start at market open via systemd
- [ ] Health monitoring and auto-restart
- [ ] Auto-apply mode for high-confidence suggestions (sample > 50)
- [ ] Daily summary reports (email or push)
- [ ] Dashboard UI (active positions, MFE/MAE scatter plots, profiles, pending suggestions)

### Phase 5: External System Integration (Future -- Evaluate If Needed)
**Goal:** Connect GUARDIAN's exit intelligence with external entry signal systems.

- [ ] Entry pattern tags for pattern-specific exit profiles
- [ ] Regime-aware exit parameter adjustment
- [ ] Shared broker client library
- [ ] Unified analytics across live and backtested trades

**Note:** Pattern-specific exit profiles only worth pursuing if data shows statistically significant MFE/MAE differences between pattern types.

---

## 10. VectorBT Pro Integration Points

VectorBT Pro provides native MFE/MAE analysis capabilities:

```python
pf = vbt.PF.from_signals(...)
pf.trades.plot_mae_returns().show()        # MAE vs Returns scatter
pf.trades.plot_mfe_returns().show()        # MFE vs Returns scatter
pf.trades.plot_expanding_mfe_returns()     # How MFE develops over time

# Parameter sweep: test different stop/target combinations
pf = vbt.PF.from_signals(
    data, entries, exits,
    sl_stop=[0.05, 0.08, 0.10, 0.12, 0.15],
    tp_stop=[0.15, 0.20, 0.25, 0.30, 0.40],
)
pf.trades.expectancy()  # Compare all 25 combinations
```

---

## 11. AI-Assisted Analysis (Phase 3+)

### Philosophy
AI (Claude) is used for **pattern recognition across trade history**, NOT for signal generation. Claude analyzes historical data to identify patterns a simple percentile model might miss.

### Export Format
Structured JSON with per-category summaries: count, win rate, avg MFE/MAE/ETD, avg hold time.

### Analysis Targets
1. MFE distribution: Are profit targets capturing enough favorable movement?
2. MAE distribution: Are stop losses calibrated to P90 of winner MAE?
3. ETD analysis: Would trailing stops help capture reverting runners?
4. Time patterns: Morning vs afternoon entries, time-to-MFE
5. Cross-category patterns: Universal insights across categories

---

## 12. Operational Considerations

### 12.1 Startup Checklist (Daily)
1. Launch GUARDIAN before market open (or auto-start on VPS)
2. Verify "GUARDIAN ACTIVE" message in logs
3. Confirm WebSocket connected
4. Check for any unmanaged overnight positions
5. Review any pending exit profile suggestions
6. Trade normally via TradingView

### 12.2 Failure Modes & Recovery

| Failure | Impact | Recovery |
|---------|--------|----------|
| WebSocket disconnects | Exits not attached to new trades | Auto-reconnect with exponential backoff |
| GUARDIAN crashes | Active OCO brackets persist at broker | State file enables recovery on restart |
| Tradier API down | Cannot submit exit orders | Alert user -- must manage manually |
| Position before GUARDIAN start | No exit bracket | Startup scan detects, warns user |
| Partial fill | Exit calculated on wrong quantity | Use executed_quantity, update on additional fills |
| Price stream disconnects | MFE/MAE not tracked | Backfill from historical data after reconnect |

### 12.3 Safety Guardrails
- GUARDIAN only places SELL orders -- never opens new positions
- All exit orders match exact fill quantity -- no over-selling
- Managed order IDs tracked to prevent recursive exit-of-exit loops
- Dry-run mode available for testing
- State persistence for crash recovery
- Exit profile changes require explicit approval (unless auto-apply in Phase 4)
- Minimum sample size (30 trades) before adaptive suggestions

---

## 13. Dependencies

### Runtime
```
websockets >= 12.0
httpx >= 0.27
pyyaml >= 6.0
pydantic >= 2.0
tzdata >= 2024.1    # Windows timezone support
```

### Optional (Phase 3+)
```
numpy >= 1.26       # Statistical analysis
vectorbtpro         # MFE/MAE visualization & parameter sweeps
pandas >= 2.0
plotly >= 5.0
jupyter
```

### External Services
- Tradier Pro account ($10/month) -- ACTIVE
- TradingView account -- ACTIVE
- TradesViz Premium -- ACTIVE (6 months of auto-synced trades)
- Python 3.12+, UV package manager

### Relationship to TradesViz
TradesViz is a data source, not a dependency:
- **Phase 0**: Bootstrap dataset (historical trades)
- **Ongoing**: Auto-syncs from broker every 24 hours for cross-validation
- **Export direction**: TradesViz -> GUARDIAN (CSV import only)
- **No API dependency**: Uses CSV export. If subscription lapses, GUARDIAN continues with its own data.

---

## 14. Success Criteria

### Phase 1: MVP
- [x] Enter trade via TradingView -> exit orders appear at Tradier within 5 seconds
- [x] Exit bracket correctly calculates percentage-based target and stop
- [x] System runs for full trading session without crashing
- [ ] Trade journal records entry, exit, PnL, classification, and exit reason

### Phase 2: Data Collection
- [ ] Zero missed fills over 20+ trading sessions
- [ ] Automatic recovery from disconnections
- [ ] No orphaned positions
- [ ] MFE/MAE data captured for every trade
- [x] EOD flatten works reliably

### Phase 3: Adaptive Intelligence (THE milestone)
- [ ] MFE/MAE analysis generates specific parameter suggestions (categories with 30+ trades)
- [ ] Suggestions include statistical reasoning and confidence levels
- [ ] At least one category adjusted based on data
- [ ] Measurable improvement in expectancy

### Phase 4: Full Deployment
- [ ] VPS runs 24/5 without intervention
- [ ] Auto-apply mode working for high-confidence suggestions
- [ ] Daily summary reports delivered
- [ ] 200+ trades processed with continuous refinement

---

## 15. Key Decisions & Open Questions

### Decided
- **Broker**: Tradier (Pro plan, $10/month)
- **Trading interface**: TradingView connected to Tradier
- **Phase 1 exit defaults**: 20% profit target, 10% stop loss, OCO bracket
- **EOD flatten**: OFF by default (user opt-in; prevents late-day scalping interference)
- **Market calendar**: Hardcoded NYSE holidays (no pandas_market_calendars dependency)
- **Priority**: HIGHEST
- **Approach**: Simple first, collect data, optimize with data later
- **MFE/MAE adaptive system**: Core project identity, not a "future enhancement"
- **AI usage**: Pattern recognition on historical data only, never signal generation
- **Trade classification**: Asset type + price bucket
- **OCO response handling**: POST returns parent ID only, follow-up GET for leg IDs

### Resolved (from v1.0 Open Questions)
1. **WebSocket vs Polling**: WebSocket confirmed working for account events. Sandbox lacks `scope-stream` for market events but production should have it.
2. **Options stop order behavior**: Testing pending with real positions.
3. **Multiple simultaneous positions**: OCO brackets are independent; multiple brackets work.

### Open Questions
1. **Day order vs GTC**: Verify Tradier's GTC support for options. If day orders don't fill, resubmit next morning?
2. **Underlying-based exits**: Phase 2 enhancement -- exit option based on underlying price (like Trade Unafraid)?
3. **Minimum sample size**: Starting at 30 trades per category. May need adjustment.
4. **TradesViz MFE/MAE export**: Dashboard "Excel" export captures visible columns. Need to verify MFE/MAE column availability and format.

---

*Consolidated from v1.0 (February 21, 2026) and v2.0 (February 25, 2026).*
*Last updated: February 26, 2026*
