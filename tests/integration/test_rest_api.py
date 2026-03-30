"""
Integration tests for Tradier REST API connectivity.

These tests hit the real Tradier sandbox API and verify:
- Authentication works (no 401)
- Position and order endpoints return valid responses
- Streaming session creation works
- Sandbox URL routing is correct
"""

import pytest

from guardian.tradier_client import TradierAPIError
from tests.integration.conftest import skip_no_credentials

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]


@skip_no_credentials
async def test_get_positions_returns_list(live_client):
    """GET positions endpoint returns a list (empty list is valid)."""
    positions = await live_client.get_positions()
    assert isinstance(positions, list)


@skip_no_credentials
async def test_get_orders_returns_list(live_client):
    """GET orders endpoint returns a list (empty list is valid)."""
    orders = await live_client.get_orders()
    assert isinstance(orders, list)


@skip_no_credentials
async def test_create_account_session_returns_string(live_client):
    """Account events session creation returns a non-empty session ID."""
    session_id = await live_client.create_account_session()
    assert isinstance(session_id, str)
    assert len(session_id) > 0


@skip_no_credentials
async def test_create_market_session_returns_string(live_client):
    """Market events session creation returns a non-empty session ID.

    Note: Sandbox tokens may lack the scope-stream permission for market
    events. This is expected -- GUARDIAN only uses account events.
    """
    try:
        session_id = await live_client.create_market_session()
        assert isinstance(session_id, str)
        assert len(session_id) > 0
    except TradierAPIError as exc:
        if "scope" in exc.detail.lower():
            pytest.skip(f"Sandbox token lacks market stream scope: {exc.detail}")
        raise


@skip_no_credentials
async def test_auth_header_accepted(live_client):
    """Verify Bearer token authentication is accepted (no 401)."""
    # If auth fails, get_positions raises TradierAPIError(401)
    try:
        await live_client.get_positions()
    except TradierAPIError as exc:
        if exc.status_code == 401:
            pytest.fail(f"Authentication rejected: {exc.detail}")
        raise


@skip_no_credentials
async def test_sandbox_base_url_correct(live_tradier_config):
    """Verify sandbox mode routes to sandbox.tradier.com."""
    assert live_tradier_config.effective_base_url == "https://sandbox.tradier.com"
    assert live_tradier_config.sandbox is True
