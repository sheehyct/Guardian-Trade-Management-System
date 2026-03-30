# Guardian Production Readiness Review

**Date:** 2026-03-13
**Reviewer:** Pre-deployment code review
**Scope:** Full codebase review for VPS deployment readiness

---

## Resolution Status

All 6 issues resolved prior to deployment. 514 tests passing.

| # | Issue | Severity | Status | Fix Summary |
|---|-------|----------|--------|-------------|
| 1 | Dry-run crash in submit_bracket | CRITICAL | RESOLVED | Dry-run guard with synthetic IDs + null checks on register_managed_order |
| 2 | WebSocket keepalive | CRITICAL | RESOLVED | 90s recv timeout + ping/pong in account_monitor.py and ws_price_source.py |
| 3 | OCO leg normalization | CRITICAL | RESOLVED | dict-to-list normalization + leg identification by type field |
| 4 | Empty credentials fail-fast | MEDIUM | RESOLVED | Startup check in run_guardian.py before entering main loop |
| 5 | Stale mfe_price after await | MEDIUM | RESOLVED | Re-read bracket.mfe_price after OCO cancel awaits |
| 6 | Shutdown race | MEDIUM | RESOLVED | await monitor.stop() in finally block (idempotent with signal handler) |

---

## Original Findings (for reference)

### 1. Dry-Run Mode Crashes in submit_bracket (exit_manager.py)

**Severity:** CRITICAL | **Confidence:** 95% | **Status:** RESOLVED

`submit_bracket()` had no dry_run guard. When `dry_run=True`, `place_oco_order()` returns
`{"dry_run": True, "method": "POST", "path": "..."}` instead of `{"order": {"id": ...}}`.
This caused a KeyError when accessing `response["order"]["id"]`.

Additionally, `run_guardian.py` passed potentially-None order IDs to
`register_managed_order()` without null checks.

**Resolution:** Added dry-run guard in `submit_bracket()` matching trailing_stop_manager
pattern (synthetic IDs, skip GET call). Added null-check loop for `register_managed_order()`.
3 new tests added.

---

### 2. WebSocket Session Expiry -- No Keepalive (account_monitor.py)

**Severity:** CRITICAL | **Confidence:** 90% | **Status:** RESOLVED

Tradier WebSocket sessions expire after 5 minutes of inactivity. The monitor sent an
initial subscription payload but never sent keepalive pings. Same issue in ws_price_source.py.

**Resolution:** Replaced `async for message in ws` with `asyncio.wait_for(ws.recv(), timeout=90)`
loop. On timeout, sends WebSocket ping/pong. If ping fails, breaks to reconnection logic.
Applied to both account_monitor.py and ws_price_source.py.

---

### 3. OCO Leg Normalization Missing (exit_manager.py)

**Severity:** CRITICAL | **Confidence:** 88% | **Status:** RESOLVED

OCO leg parsing used hardcoded list indices without normalizing Tradier's single-item-as-dict
response format. Leg order was assumed but not guaranteed.

**Resolution:** Normalize `order_detail["leg"]` with `isinstance(legs, dict)` check.
Identify profit vs stop legs by `type` field ("limit" vs "stop"). Added error log for
unexpected leg configurations. 2 new tests (reversed order, single-leg dict).

---

### 4. No Fail-Fast on Empty Credentials (config.py)

**Severity:** MEDIUM | **Confidence:** 85% | **Status:** RESOLVED

System started normally with empty credentials and only failed on first API call.

**Resolution:** Added startup check in `run_guardian.py` -- exits with clear error message
if `not config.dry_run and not config.tradier.is_configured`. Dry-run mode still works
without credentials.

---

### 5. Stale mfe_price After Await (trailing_stop_manager.py)

**Severity:** MEDIUM | **Confidence:** 82% | **Status:** RESOLVED

`_activate_trailing` read `bracket.mfe_price` before OCO cancel awaits, then used the
potentially stale value afterward.

**Resolution:** Re-read `bracket.mfe_price` after cancel phase, with `entry_price` fallback
if None.

---

### 6. Shutdown Race in run_guardian.py

**Severity:** MEDIUM | **Confidence:** 83% | **Status:** RESOLVED

`asyncio.ensure_future(monitor.stop())` in signal handler was never awaited.

**Resolution:** Added `await monitor.stop()` in the finally block. `stop()` is idempotent
(safe to call from both signal handler and finally block).

---

## Clean Areas (No Issues Found)

- No hardcoded IPs, tokens, or credentials in source code
- Atomic write pattern correctly implemented for state persistence
- OCO indexed-key format matches Tradier API spec
- Exit rules math (profit_target, stop_loss calculations) is correct
- Config sourced properly from env vars via Pydantic BaseSettings
- VIX regime override logic is sound

---

**Source:** Pre-deployment code review
**Resolution:** Production readiness session (2026-03-13)
