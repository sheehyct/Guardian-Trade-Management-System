# GUARDIAN Development Concerns & Risk Areas

## Context
This document captures critical design concerns and potential failure modes identified during a detailed review of the GUARDIAN system concept. These should be referenced throughout development and testing to ensure they are addressed or consciously accepted as known limitations.

GUARDIAN is a semi-autonomous exit management system. The operator enters trades manually; GUARDIAN manages all exits based on MFE (Maximum Favorable Excursion) and MAE (Maximum Adverse Excursion) analysis derived from 700+ historical trades imported from TradesViz. The system uses the Tradier API for execution.

---

## 1. Untested Entry Quality Assumption

**The Risk:** GUARDIAN's entire premise is that the operator's entries are good and exits are the problem. However, this assumption has never been validated with clean data. Historical P&L reflects both entry AND exit quality combined — we cannot isolate entry quality from the existing dataset because exits were emotionally driven.

**Why It Matters:** If entries are weaker than assumed, optimizing exits alone won't produce the expected improvement. GUARDIAN could execute perfect exits on mediocre entries and still underperform expectations.

**Mitigation:**
- Treat the first 50+ GUARDIAN-managed trades as a validation dataset, not a proven system.
- Track entry quality metrics independently (e.g., what percentage of trades reach at least 1R favorable before any adverse move).
- Build reporting that separates entry assessment from exit assessment so the operator can evaluate whether the "entries are good, exits are bad" thesis holds up under systematic management.
- Do NOT tune exit parameters until this validation sample is complete.

---

## 2. Sample Size Fragmentation

**The Risk:** 700 trades is the total pool. Once segmented by asset type (indices vs. equities), price tier, and ATR bucket, individual cells may contain very few trades. Exit parameters derived from small samples (e.g., 8-12 trades in a bucket) will have wide confidence intervals and may produce false precision — the system appears to "know" the optimal exit is 147% when the real confidence interval is ±80%.

**Why It Matters:** GUARDIAN will execute exits with conviction based on statistics that may not be statistically significant. Thin buckets produce unreliable MFE/MAE envelopes.

**Mitigation:**
- Establish a minimum sample size threshold per bucket (suggest N ≥ 20-30 minimum for any bucket to generate exit parameters).
- For buckets below the threshold, fall back to a broader parent bucket (e.g., if "TSLA options, $180-$220 price tier, ATR 3-5%" has only 6 trades, fall back to "equity options, $150-$250 tier" or similar).
- Implement a hierarchical bucketing system: specific bucket → broader bucket → global defaults, with automatic fallback logic.
- Log and surface which bucket level is driving each exit decision so the operator has transparency into confidence level.
- As new GUARDIAN-managed trades accumulate, re-evaluate bucket granularity periodically.

---

## 3. Market Regime Dependency

**The Risk:** The 700 historical trades span multiple market regimes (trending, choppy/mean-reverting, high volatility, low volatility). MFE/MAE distributions are regime-dependent. A QQQ 0DTE in a trending bull market with VIX at 12 has a completely different MFE profile than the same trade in a choppy market with VIX at 25. Averaging across regimes produces exit parameters that are suboptimal in ALL regimes — too early in trends, too late in chop.

**Why It Matters:** This is potentially the largest source of systematic error in GUARDIAN. The exit parameters could be "right on average" but wrong most of the time because markets are usually in a specific regime, not in the average regime.

**Mitigation (v1 — minimum viable):**
- At minimum, tag historical trades with a basic regime indicator (e.g., VIX level at entry, or a simple trend/chop classification based on higher timeframe context).
- Analyze whether MFE/MAE distributions differ meaningfully across regimes in the historical data before deciding whether to segment by regime.
- If regime differences are significant, add regime as a bucketing dimension (accepting that this further fragments sample sizes — see Concern #2).

**Mitigation (v2+ — aspirational):**
- External regime classification systems could eventually add value here. If a separate system can classify current market regime, GUARDIAN could select the appropriate exit profile dynamically.
- For v1, accept that regime-averaged exits are a known compromise and document it as a limitation.

---

## 4. 0DTE Options and Gamma Nonlinearity

**The Risk:** Near-expiration options (especially 0DTE) exhibit nonlinear gamma behavior. The relationship between a $2 move in the underlying and the option's P&L becomes increasingly unstable as expiration approaches. A $2 move at 10:00 AM might produce a 200% option gain; the same $2 move at 2:30 PM might produce 400% or 50% depending on proximity to the strike and remaining time value.

**Why It Matters:** If exit logic uses underlying price movement as a proxy for when to exit, it will get badly fooled on 0DTE trades, especially in the last 90 minutes before expiration. The MFE/MAE envelopes need to be based on the actual option P&L, not the underlying's behavior.

**Mitigation:**
- All exit thresholds MUST be based on the actual option position P&L (percentage gain/loss on the option itself), NOT on underlying price movement.
- Consider time-of-day as an additional factor for 0DTE exit profiles. The statistical behavior of 0DTE options changes dramatically between morning and afternoon sessions.
- Consider implementing a hard time-based exit rule for 0DTE (e.g., close all 0DTE positions by a configurable time like 3:30 PM ET regardless of P&L) as a safety net against expiration-hour gamma risk.
- 0DTE trades should likely be their own bucket entirely, separate from longer-dated options on the same underlying.

---

## 5. Psychological Override Risk (Post-Deployment)

**The Risk:** After deployment, GUARDIAN will occasionally exit trades that then continue running. The operator will see trades that were closed at 150% based on the MFE profile, then watch the position continue to 300%. Intellectually the operator understands GUARDIAN is optimizing across the distribution. Emotionally, it feels like the system cost money.

**Why It Matters:** This creates pressure to adjust exit parameters upward ("let winners run more"), which gradually erodes the statistical discipline that was the entire purpose of the system. Emotion re-enters through the back door of "parameter tuning."

**Mitigation:**
- Establish a hard rule BEFORE deployment: no parameter adjustments until N ≥ 50 managed exits (or similar threshold agreed upon in advance).
- Build reporting that shows GUARDIAN's aggregate performance vs. the operator's historical emotional exits, not individual trade comparisons. The value shows up in the distribution, not in any single trade.
- Log every instance where the operator would have overridden GUARDIAN (optional manual "I would have held" flag) so that after the validation period, there's data on whether the operator's instinct or GUARDIAN's rules performed better in aggregate.
- Consider a "GUARDIAN scorecard" that periodically reports: "Of your last 50 exits, GUARDIAN outperformed what your historical behavior would have done on X% of them."

---

## 6. General Implementation Notes

- GUARDIAN should be treated as fully autonomous post-entry. No override window, no confirmation prompts. The operator enters the trade manually; GUARDIAN handles everything after that. Any override mechanism reintroduces the exact emotional interference the system is designed to eliminate.
- Every GUARDIAN-managed trade produces a clean data point for analysis. This is a valuable side effect -- the operator's first-ever dataset of entries paired with systematic (non-emotional) exits.
- Tradier is the execution platform. Ensure robust error handling around API connectivity, order rejection, and partial fills. A missed exit due to an API timeout is worse than a bad exit.
- Build kill switches for catastrophic scenarios (e.g., flash crash, exchange halt, API outage), but these should be system-level safety nets, not trade-level emotional overrides.

---

## Priority Hierarchy for Development

1. Core exit logic with MFE/MAE profiles from historical data
2. Proper bucket segmentation with fallback hierarchy
3. 0DTE-specific handling
4. Reporting and validation tracking (entry quality assessment, GUARDIAN vs. historical performance)
5. Regime awareness (can be v2)
6. External system integration / feedback loop (v3+)
