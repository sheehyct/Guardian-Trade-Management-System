"""Tests for TradierClient — uses respx to mock httpx."""

import httpx
import pytest
import respx

from guardian.config import TradierConfig
from guardian.tradier_client import TradierAPIError, TradierClient


# ------------------------------------------------------------------ helpers


@pytest.fixture
def base_url(tradier_config: TradierConfig) -> str:
    return tradier_config.effective_base_url


# ------------------------------------------------------------------ tests


@pytest.mark.asyncio
async def test_create_account_session(tradier_config, base_url):
    """create_account_session returns the session id string."""
    with respx.mock(base_url=base_url) as router:
        router.post("/v1/accounts/events/session").mock(
            return_value=httpx.Response(
                200,
                json={"stream": {"sessionid": "sess-abc-123", "url": "wss://..."}},
            )
        )

        async with TradierClient(tradier_config) as client:
            session_id = await client.create_account_session()

        assert session_id == "sess-abc-123"


@pytest.mark.asyncio
async def test_get_positions(tradier_config, base_url, mock_positions_response):
    """get_positions parses a list of positions."""
    with respx.mock(base_url=base_url) as router:
        router.get(f"/v1/accounts/{tradier_config.account_id}/positions").mock(
            return_value=httpx.Response(200, json=mock_positions_response)
        )

        async with TradierClient(tradier_config) as client:
            positions = await client.get_positions()

        assert len(positions) == 1
        assert positions[0]["symbol"] == "SPY260220C00600000"
        assert positions[0]["quantity"] == 1.0


@pytest.mark.asyncio
async def test_get_positions_empty(tradier_config, base_url):
    """get_positions returns [] when Tradier sends null positions."""
    with respx.mock(base_url=base_url) as router:
        router.get(f"/v1/accounts/{tradier_config.account_id}/positions").mock(
            return_value=httpx.Response(200, json={"positions": "null"})
        )

        async with TradierClient(tradier_config) as client:
            positions = await client.get_positions()

        assert positions == []


@pytest.mark.asyncio
async def test_get_positions_none(tradier_config, base_url):
    """get_positions returns [] when positions key is None."""
    with respx.mock(base_url=base_url) as router:
        router.get(f"/v1/accounts/{tradier_config.account_id}/positions").mock(
            return_value=httpx.Response(200, json={"positions": None})
        )

        async with TradierClient(tradier_config) as client:
            positions = await client.get_positions()

        assert positions == []


@pytest.mark.asyncio
async def test_place_oco_order(tradier_config, base_url, mock_oco_response):
    """place_oco_order sends correct form data and returns response."""
    with respx.mock(base_url=base_url) as router:
        route = router.post(f"/v1/accounts/{tradier_config.account_id}/orders").mock(
            return_value=httpx.Response(200, json=mock_oco_response)
        )

        async with TradierClient(tradier_config) as client:
            result = await client.place_oco_order(
                option_symbol="SPY260220C00600000",
                quantity=1,
                profit_limit_price=6.00,
                stop_price=4.50,
            )

        assert result["order"]["id"] == 99999
        # Verify request body keys
        request = route.calls.last.request
        body = request.content.decode()
        assert "class=oco" in body
        assert "type%5B0%5D=limit" in body or "type[0]=limit" in body
        assert "type%5B1%5D=stop" in body or "type[1]=stop" in body
        assert "side%5B0%5D=sell_to_close" in body or "side[0]=sell_to_close" in body


@pytest.mark.asyncio
async def test_cancel_order(tradier_config, base_url):
    """cancel_order sends a DELETE and returns True."""
    with respx.mock(base_url=base_url) as router:
        router.delete(
            f"/v1/accounts/{tradier_config.account_id}/orders/100001"
        ).mock(return_value=httpx.Response(200, json={"order": {"id": 100001, "status": "ok"}}))

        async with TradierClient(tradier_config) as client:
            ok = await client.cancel_order(100001)

        assert ok is True


@pytest.mark.asyncio
async def test_retry_on_503(tradier_config, base_url):
    """_request retries on 503 and succeeds on subsequent attempt."""
    with respx.mock(base_url=base_url) as router:
        route = router.get(
            f"/v1/accounts/{tradier_config.account_id}/positions"
        ).mock(
            side_effect=[
                httpx.Response(503, text="Service Unavailable"),
                httpx.Response(200, json={"positions": "null"}),
            ]
        )

        async with TradierClient(tradier_config) as client:
            positions = await client.get_positions()

        assert positions == []
        assert route.call_count == 2


@pytest.mark.asyncio
async def test_error_on_401(tradier_config, base_url):
    """401 raises TradierAPIError immediately without retry."""
    with respx.mock(base_url=base_url) as router:
        route = router.get(
            f"/v1/accounts/{tradier_config.account_id}/positions"
        ).mock(return_value=httpx.Response(401, text="Unauthorized"))

        async with TradierClient(tradier_config) as client:
            with pytest.raises(TradierAPIError) as exc_info:
                await client.get_positions()

        assert exc_info.value.status_code == 401
        assert route.call_count == 1


@pytest.mark.asyncio
async def test_dry_run_mode(tradier_config):
    """In dry-run mode, no HTTP requests are made; a synthetic dict is returned."""
    async with TradierClient(tradier_config, dry_run=True) as client:
        result = await client._request("POST", "/v1/accounts/events/session")

    assert result["dry_run"] is True
    assert result["method"] == "POST"
    assert result["path"] == "/v1/accounts/events/session"


@pytest.mark.asyncio
async def test_get_orders(tradier_config, base_url, mock_orders_response):
    """get_orders parses orders list."""
    with respx.mock(base_url=base_url) as router:
        router.get(f"/v1/accounts/{tradier_config.account_id}/orders").mock(
            return_value=httpx.Response(200, json=mock_orders_response)
        )

        async with TradierClient(tradier_config) as client:
            orders = await client.get_orders()

        assert len(orders) == 1
        assert orders[0]["id"] == 100001


@pytest.mark.asyncio
async def test_get_order(tradier_config, base_url):
    """get_order fetches a single order by ID."""
    order_data = {"order": {"id": 100001, "status": "pending", "type": "limit"}}
    with respx.mock(base_url=base_url) as router:
        router.get(
            f"/v1/accounts/{tradier_config.account_id}/orders/100001"
        ).mock(return_value=httpx.Response(200, json=order_data))

        async with TradierClient(tradier_config) as client:
            order = await client.get_order(100001)

        assert order["id"] == 100001


@pytest.mark.asyncio
async def test_get_quote(tradier_config, base_url):
    """get_quote returns parsed quote data."""
    with respx.mock(base_url=base_url) as router:
        router.get("/v1/markets/quotes").mock(
            return_value=httpx.Response(
                200,
                json={
                    "quotes": {
                        "quote": {
                            "symbol": "VIX",
                            "last": 18.5,
                            "bid": 18.4,
                            "ask": 18.6,
                        }
                    }
                },
            )
        )

        async with TradierClient(tradier_config) as client:
            quote = await client.get_quote("VIX")

        assert quote["symbol"] == "VIX"
        assert quote["last"] == 18.5


@pytest.mark.asyncio
async def test_get_quote_dry_run(tradier_config):
    """get_quote works in dry-run mode (does NOT return dry_run dict)."""
    with respx.mock(base_url=tradier_config.effective_base_url) as router:
        router.get("/v1/markets/quotes").mock(
            return_value=httpx.Response(
                200,
                json={
                    "quotes": {
                        "quote": {
                            "symbol": "VIX",
                            "last": 20.0,
                        }
                    }
                },
            )
        )

        async with TradierClient(tradier_config, dry_run=True) as client:
            quote = await client.get_quote("VIX")

        assert "dry_run" not in quote
        assert quote["symbol"] == "VIX"
        assert quote["last"] == 20.0


@pytest.mark.asyncio
async def test_get_quote_list_response(tradier_config, base_url):
    """get_quote returns first item when Tradier wraps multiple quotes in list."""
    with respx.mock(base_url=base_url) as router:
        router.get("/v1/markets/quotes").mock(
            return_value=httpx.Response(
                200,
                json={
                    "quotes": {
                        "quote": [
                            {"symbol": "VIX", "last": 18.5},
                            {"symbol": "SPY", "last": 500.0},
                        ]
                    }
                },
            )
        )

        async with TradierClient(tradier_config) as client:
            quote = await client.get_quote("VIX")

        assert quote["symbol"] == "VIX"


@pytest.mark.asyncio
async def test_dry_run_unchanged_for_other_methods(tradier_config):
    """Existing _request dry-run behavior still returns synthetic dict for non-skip methods."""
    async with TradierClient(tradier_config, dry_run=True) as client:
        result = await client._request("POST", "/v1/accounts/events/session")

    assert result["dry_run"] is True
    assert result["method"] == "POST"


@pytest.mark.asyncio
async def test_get_quotes_multiple(tradier_config, base_url):
    """get_quotes returns dict keyed by symbol for multiple symbols."""
    with respx.mock(base_url=base_url) as router:
        router.get("/v1/markets/quotes").mock(
            return_value=httpx.Response(
                200,
                json={
                    "quotes": {
                        "quote": [
                            {"symbol": "SPY260301C00610000", "last": 3.50, "bid": 3.40, "ask": 3.60},
                            {"symbol": "QQQ260301P00500000", "last": 2.10, "bid": 2.00, "ask": 2.20},
                        ]
                    }
                },
            )
        )

        async with TradierClient(tradier_config) as client:
            quotes = await client.get_quotes(
                ["SPY260301C00610000", "QQQ260301P00500000"]
            )

    assert len(quotes) == 2
    assert quotes["SPY260301C00610000"]["last"] == 3.50
    assert quotes["QQQ260301P00500000"]["last"] == 2.10


@pytest.mark.asyncio
async def test_get_quotes_single(tradier_config, base_url):
    """get_quotes handles single-symbol response (dict, not list)."""
    with respx.mock(base_url=base_url) as router:
        router.get("/v1/markets/quotes").mock(
            return_value=httpx.Response(
                200,
                json={
                    "quotes": {
                        "quote": {"symbol": "SPY260301C00610000", "last": 3.50}
                    }
                },
            )
        )

        async with TradierClient(tradier_config) as client:
            quotes = await client.get_quotes(["SPY260301C00610000"])

    assert len(quotes) == 1
    assert quotes["SPY260301C00610000"]["last"] == 3.50


@pytest.mark.asyncio
async def test_get_quotes_empty_list(tradier_config):
    """get_quotes with empty list returns empty dict without API call."""
    async with TradierClient(tradier_config) as client:
        quotes = await client.get_quotes([])

    assert quotes == {}


@pytest.mark.asyncio
async def test_get_quotes_dry_run(tradier_config):
    """get_quotes works in dry-run mode (skip_dry_run bypasses dry-run)."""
    with respx.mock(base_url=tradier_config.effective_base_url) as router:
        router.get("/v1/markets/quotes").mock(
            return_value=httpx.Response(
                200,
                json={
                    "quotes": {
                        "quote": [
                            {"symbol": "SPY260301C00610000", "last": 3.50},
                        ]
                    }
                },
            )
        )

        async with TradierClient(tradier_config, dry_run=True) as client:
            quotes = await client.get_quotes(["SPY260301C00610000"])

    assert "dry_run" not in quotes
    assert quotes["SPY260301C00610000"]["last"] == 3.50


@pytest.mark.asyncio
async def test_place_stop_order(tradier_config, base_url):
    """place_stop_order sends correct form data for option stop sell."""
    with respx.mock(base_url=base_url) as router:
        route = router.post(
            f"/v1/accounts/{tradier_config.account_id}/orders"
        ).mock(
            return_value=httpx.Response(
                200, json={"order": {"id": 300001, "status": "ok"}}
            )
        )

        async with TradierClient(tradier_config) as client:
            result = await client.place_stop_order(
                option_symbol="SPY260301C00610000",
                quantity=1,
                stop_price=4.68,
            )

        assert result["order"]["id"] == 300001
        body = route.calls.last.request.content.decode()
        assert "class=option" in body
        assert "type=stop" in body
        assert "stop=4.68" in body
        assert "side=sell_to_close" in body
        assert "SPY260301C00610000" in body
        assert "duration=day" in body


@pytest.mark.asyncio
async def test_place_stop_order_dry_run(tradier_config):
    """place_stop_order in dry-run mode returns synthetic dict."""
    async with TradierClient(tradier_config, dry_run=True) as client:
        result = await client.place_stop_order(
            option_symbol="SPY260301C00610000",
            quantity=1,
            stop_price=4.68,
        )

    assert result["dry_run"] is True
    assert result["method"] == "POST"


@pytest.mark.asyncio
async def test_place_market_order(tradier_config, base_url):
    """place_market_order sends correct form data for option market sell."""
    with respx.mock(base_url=base_url) as router:
        route = router.post(
            f"/v1/accounts/{tradier_config.account_id}/orders"
        ).mock(
            return_value=httpx.Response(
                200, json={"order": {"id": 200001, "status": "ok"}}
            )
        )

        async with TradierClient(tradier_config) as client:
            result = await client.place_market_order(
                option_symbol="SPY260320C00600000",
                quantity=1,
                side="sell_to_close",
            )

        assert result["order"]["id"] == 200001
        body = route.calls.last.request.content.decode()
        assert "class=option" in body
        assert "type=market" in body
        assert "side=sell_to_close" in body
        assert "SPY260320C00600000" in body
        assert "duration=day" in body
