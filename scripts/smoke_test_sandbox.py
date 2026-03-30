"""
Smoke test for Tradier sandbox integration.

Runs 6 sequential checks to validate GUARDIAN's connection to the Tradier
sandbox API. Each check prints PASS/FAIL with details.

Usage: uv run python scripts/smoke_test_sandbox.py
"""

import asyncio
import json
import sys
from pathlib import Path

# Ensure project root is on sys.path
sys.path.insert(0, str(Path(__file__).parent.parent))

from guardian.config import load_config  # noqa: E402
from guardian.tradier_client import TradierClient, TradierAPIError  # noqa: E402

try:
    import websockets
except ImportError:
    websockets = None  # type: ignore[assignment]


def banner(num: int, label: str) -> None:
    print(f"\n{'='*60}")
    print(f"  CHECK {num}: {label}")
    print(f"{'='*60}")


def result(passed: bool, detail: str = "") -> None:
    tag = "PASS" if passed else "FAIL"
    msg = f"  [{tag}]"
    if detail:
        msg += f" {detail}"
    print(msg)


async def main() -> int:
    failures = 0

    # ------------------------------------------------------------------
    # CHECK 1: Load config, verify credentials
    # ------------------------------------------------------------------
    banner(1, "Config + Credentials")
    try:
        config = load_config(sandbox=True)
        has_creds = config.tradier.is_configured
        result(has_creds, f"token={'*'*8}...{config.tradier.api_token[-4:]}, "
               f"account={config.tradier.account_id}")
        if not has_creds:
            print("  Cannot continue without credentials. Add them to .env")
            return 1
    except Exception as exc:
        result(False, str(exc))
        return 1

    async with TradierClient(config.tradier) as client:

        # --------------------------------------------------------------
        # CHECK 2: GET positions (REST connectivity + auth)
        # --------------------------------------------------------------
        banner(2, "GET /v1/accounts/{id}/positions")
        try:
            positions = await client.get_positions()
            result(True, f"Returned {len(positions)} position(s)")
        except TradierAPIError as exc:
            result(False, f"API error: {exc}")
            failures += 1
        except Exception as exc:
            result(False, f"Unexpected error: {exc}")
            failures += 1

        # --------------------------------------------------------------
        # CHECK 3: GET orders (REST connectivity)
        # --------------------------------------------------------------
        banner(3, "GET /v1/accounts/{id}/orders")
        try:
            orders = await client.get_orders()
            result(True, f"Returned {len(orders)} order(s)")
        except TradierAPIError as exc:
            result(False, f"API error: {exc}")
            failures += 1
        except Exception as exc:
            result(False, f"Unexpected error: {exc}")
            failures += 1

        # --------------------------------------------------------------
        # CHECK 4: POST account events session (streaming session)
        # --------------------------------------------------------------
        banner(4, "POST /v1/accounts/events/session")
        session_id = None
        try:
            session_id = await client.create_account_session()
            result(bool(session_id), f"Session ID: {session_id[:20]}...")
        except TradierAPIError as exc:
            result(False, f"API error: {exc}")
            failures += 1
        except Exception as exc:
            result(False, f"Unexpected error: {exc}")
            failures += 1

        # --------------------------------------------------------------
        # CHECK 5: WebSocket connect + subscribe
        # --------------------------------------------------------------
        banner(5, "WebSocket Connect + Subscribe")
        if websockets is None:
            result(False, "websockets package not installed")
            failures += 1
        elif not session_id:
            result(False, "Skipped (no session ID from check 4)")
            failures += 1
        else:
            ws_url = f"{config.tradier.effective_ws_url}/v1/accounts/events"
            try:
                async with websockets.connect(ws_url) as ws:
                    payload = json.dumps({
                        "events": ["order"],
                        "sessionid": session_id,
                        "excludeAccounts": [],
                    })
                    await ws.send(payload)
                    # Wait up to 10 seconds for any message (heartbeat or data)
                    try:
                        msg = await asyncio.wait_for(ws.recv(), timeout=10.0)
                        result(True, f"Received message: {str(msg)[:80]}")
                    except asyncio.TimeoutError:
                        result(True, "Connected OK (no message within 10s, normal for idle sandbox)")
            except Exception as exc:
                result(False, f"WebSocket error: {exc}")
                failures += 1

        # --------------------------------------------------------------
        # CHECK 6: OCO bracket format validation
        # --------------------------------------------------------------
        banner(6, "POST OCO Bracket (format validation)")
        # Use a fake option symbol -- we expect rejection, but the ERROR
        # MESSAGE tells us if the format is accepted:
        #   "no position" / "insufficient" = format OK, just no shares to sell
        #   "invalid parameter" / "unknown" = format is WRONG
        fake_symbol = "SPY260223C00600000"
        try:
            resp = await client.place_oco_order(
                option_symbol=fake_symbol,
                quantity=1,
                profit_limit_price=999.99,
                stop_price=0.01,
            )
            # OCO accepted -- verify response structure and cancel
            order_id = resp.get("order", {}).get("id")
            # Check the key path that exit_manager.py:85 uses
            legs = resp.get("order", {}).get("leg")
            if legs and isinstance(legs, list) and len(legs) == 2:
                leg0_id = legs[0].get("id")
                leg1_id = legs[1].get("id")
                result(True, f"OCO accepted (order={order_id}, legs=[{leg0_id}, {leg1_id}])")
            else:
                result(True, f"OCO accepted (order_id={order_id}), legs structure: {type(legs)}")
            # Try to cancel -- sandbox may have already processed it
            if order_id:
                try:
                    await client.cancel_order(order_id)
                except TradierAPIError:
                    pass  # Order already processed, not a failure
        except TradierAPIError as exc:
            detail_lower = exc.detail.lower()
            # These errors mean the FORMAT was accepted, just can't execute
            format_ok = any(kw in detail_lower for kw in [
                "no position", "insufficient", "cannot sell",
                "not enough", "quantity exceeds", "margin",
                "not permitted", "closing transaction",
            ])
            # These errors mean the FORMAT itself is wrong
            format_bad = any(kw in detail_lower for kw in [
                "invalid parameter", "unknown field", "invalid class",
                "missing required", "invalid value",
            ])
            if format_ok:
                result(True, f"Format accepted (rejection reason: {exc.detail[:80]})")
            elif format_bad:
                result(False, f"FORMAT REJECTED: {exc.detail[:120]}")
                failures += 1
            else:
                # Ambiguous -- log it and let the user decide
                result(False, f"Unclear rejection: {exc.detail[:120]}")
                failures += 1
        except Exception as exc:
            result(False, f"Unexpected error: {exc}")
            failures += 1

    # ------------------------------------------------------------------
    # Summary
    # ------------------------------------------------------------------
    print(f"\n{'='*60}")
    if failures == 0:
        print("  ALL CHECKS PASSED")
    else:
        print(f"  {failures} CHECK(S) FAILED")
    print(f"{'='*60}\n")

    return failures


if __name__ == "__main__":
    exit_code = asyncio.run(main())
    sys.exit(exit_code)
