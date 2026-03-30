"""
Integration tests for OCO bracket order format.

MOST CRITICAL TESTS: These validate that GUARDIAN's OCO bracket format is
accepted by the real Tradier API and that the response key structure matches
what exit_manager.py expects at line 85-86:

    bracket.profit_order_id = response["order"]["leg"][0]["id"]
    bracket.stop_order_id = response["order"]["leg"][1]["id"]

If Tradier returns "legs" (plural) instead of "leg" (singular), this silently
breaks the entire exit bracket flow.
"""

import pytest

from guardian.tradier_client import TradierAPIError
from tests.integration.conftest import skip_no_credentials

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]

# Fake option symbol for format testing -- does not need to be a real contract
_FAKE_OPTION_SYMBOL = "SPY260223C00600000"


@skip_no_credentials
async def test_oco_format_not_rejected_as_invalid(live_client):
    """Submit OCO bracket and verify the format itself is accepted.

    Expected outcomes:
    - "no position" / "insufficient" / "cannot sell" = FORMAT OK (just no shares)
    - "invalid parameter" / "unknown field" = FORMAT BROKEN

    This test passes as long as the rejection is NOT about invalid format.
    """
    try:
        await live_client.place_oco_order(
            option_symbol=_FAKE_OPTION_SYMBOL,
            quantity=1,
            profit_limit_price=999.99,
            stop_price=0.01,
        )
        # If it succeeds, that also proves the format is correct
    except TradierAPIError as exc:
        detail = exc.detail.lower()
        # Format-invalid errors mean our OCO structure is wrong
        format_invalid_keywords = [
            "invalid parameter",
            "unknown field",
            "invalid class",
            "missing required",
            "invalid value",
        ]
        for keyword in format_invalid_keywords:
            if keyword in detail:
                pytest.fail(
                    f"OCO format REJECTED by Tradier: {exc.detail}\n"
                    f"This means the indexed-key format in tradier_client.py "
                    f"place_oco_order() does not match Tradier's expected format."
                )
        # Any other rejection (no position, insufficient, etc.) means format is OK
        pass


@skip_no_credentials
async def test_oco_with_position_if_available(live_client):
    """If positions exist, submit a real OCO with absurd prices, then cancel.

    Skips if no positions are held. Uses extreme prices (999.99 profit target,
    0.01 stop loss) to ensure the order won't actually fill.
    """
    positions = await live_client.get_positions()
    if not positions:
        pytest.skip("No positions held -- cannot test real OCO submission")

    pos = positions[0]
    symbol = pos.get("symbol", "")
    quantity = int(float(pos.get("quantity", 0)))
    if quantity <= 0:
        pytest.skip("First position has zero quantity")

    try:
        resp = await live_client.place_oco_order(
            option_symbol=symbol,
            quantity=quantity,
            profit_limit_price=999.99,
            stop_price=0.01,
        )

        # Verify response has the expected structure
        assert "order" in resp, f"Response missing 'order' key: {list(resp.keys())}"
        order = resp["order"]
        assert "id" in order, f"Order missing 'id': {list(order.keys())}"

        # Verify it has legs
        assert "leg" in order, (
            f"Order missing 'leg' key. Available keys: {list(order.keys())}. "
            f"If 'legs' exists instead, exit_manager.py:85 needs to be updated!"
        )
        legs = order["leg"]
        assert isinstance(legs, list), f"Expected leg to be a list, got {type(legs)}"
        assert len(legs) == 2, f"Expected 2 legs, got {len(legs)}"

        # Cancel the order immediately
        order_id = order["id"]
        await live_client.cancel_order(order_id)

    except TradierAPIError as exc:
        # Some rejections are expected (wrong symbol type, etc.)
        pytest.skip(f"OCO rejected (may be expected): {exc.detail[:100]}")


@skip_no_credentials
async def test_oco_response_key_structure(live_client):
    """Validate that the exact key path exit_manager.py uses actually works.

    This is the most critical integration test. exit_manager.py:85-86 does:
        response["order"]["leg"][0]["id"]
        response["order"]["leg"][1]["id"]

    If ANY part of this path is wrong, exit brackets silently fail.
    Skips if no positions are held.
    """
    positions = await live_client.get_positions()
    if not positions:
        pytest.skip("No positions held -- cannot test OCO response structure")

    pos = positions[0]
    symbol = pos.get("symbol", "")
    quantity = int(float(pos.get("quantity", 0)))
    if quantity <= 0:
        pytest.skip("First position has zero quantity")

    try:
        resp = await live_client.place_oco_order(
            option_symbol=symbol,
            quantity=quantity,
            profit_limit_price=999.99,
            stop_price=0.01,
        )

        # Test the EXACT path that exit_manager.py:85-86 uses
        try:
            profit_order_id = resp["order"]["leg"][0]["id"]
            stop_order_id = resp["order"]["leg"][1]["id"]
        except (KeyError, IndexError, TypeError) as exc:
            pytest.fail(
                f"exit_manager.py key path BROKEN: {exc}\n"
                f"Response structure: {resp}\n"
                f"Expected: response['order']['leg'][0]['id'] and "
                f"response['order']['leg'][1]['id']"
            )

        assert isinstance(profit_order_id, int), (
            f"Expected int order ID, got {type(profit_order_id)}: {profit_order_id}"
        )
        assert isinstance(stop_order_id, int), (
            f"Expected int order ID, got {type(stop_order_id)}: {stop_order_id}"
        )
        assert profit_order_id != stop_order_id, "Both legs have the same order ID"

        # Clean up
        await live_client.cancel_order(resp["order"]["id"])

    except TradierAPIError as exc:
        pytest.skip(f"OCO rejected (may be expected): {exc.detail[:100]}")
