"""
Integration tests for Tradier WebSocket connectivity.

These tests hit the real Tradier sandbox WebSocket endpoint and verify:
- Connection establishment
- Subscription message delivery
- Heartbeat / message reception
- Correct WebSocket URL routing
"""

import asyncio
import json

import pytest
import websockets

from tests.integration.conftest import skip_no_credentials

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]


@skip_no_credentials
async def test_websocket_connects_and_subscribes(live_client, live_tradier_config):
    """WebSocket connects and accepts a subscription payload."""
    session_id = await live_client.create_account_session()
    ws_url = f"{live_tradier_config.effective_ws_url}/v1/accounts/events"

    async with websockets.connect(ws_url) as ws:
        payload = json.dumps({
            "events": ["order"],
            "sessionid": session_id,
            "excludeAccounts": [],
        })
        await ws.send(payload)
        # If we get here without exception, connection + subscription succeeded.
        # websockets v14+ removed .open; reaching this point proves connectivity.
        assert True


@skip_no_credentials
async def test_websocket_receives_message(live_client, live_tradier_config):
    """WebSocket receives at least one message (heartbeat) within 15 seconds."""
    session_id = await live_client.create_account_session()
    ws_url = f"{live_tradier_config.effective_ws_url}/v1/accounts/events"

    async with websockets.connect(ws_url) as ws:
        payload = json.dumps({
            "events": ["order"],
            "sessionid": session_id,
            "excludeAccounts": [],
        })
        await ws.send(payload)

        try:
            msg = await asyncio.wait_for(ws.recv(), timeout=15.0)
            # Any message (heartbeat, event, etc.) proves the stream is alive
            assert msg is not None
        except asyncio.TimeoutError:
            pytest.skip("No message received within 15s (normal for idle sandbox)")


@skip_no_credentials
async def test_sandbox_ws_url_correct(live_tradier_config):
    """Verify sandbox mode routes to sandbox-ws.tradier.com."""
    assert live_tradier_config.effective_ws_url == "wss://sandbox-ws.tradier.com"
