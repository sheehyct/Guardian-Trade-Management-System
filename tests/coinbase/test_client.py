"""Tests for CoinbaseClient async wrapper."""

from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from guardian.coinbase.client import CoinbaseAPIError, CoinbaseClient
from guardian.coinbase.config import CoinbaseApiConfig


@pytest.fixture
def api_config():
    return CoinbaseApiConfig(
        api_key_name="organizations/test/apiKeys/key1",
        api_key_secret="-----BEGIN EC PRIVATE KEY-----\ntest\n-----END EC PRIVATE KEY-----\n",
    )


@pytest.fixture
def dry_run_client(api_config):
    """Client in dry-run mode (no SDK needed)."""
    client = CoinbaseClient(api_config, dry_run=True)
    return client


class _FakeObj:
    """Simple object that exposes attributes and supports __dict__ access."""
    def __init__(self, **kwargs):
        for k, v in kwargs.items():
            object.__setattr__(self, k, v)


@pytest.fixture
def mock_sdk():
    """Mock SDK client with common methods."""
    sdk = MagicMock()

    position = _FakeObj(
        product_id="CL-28MAR26-CDE",
        side="LONG",
        number_of_contracts="1",
        current_price="68.50",
        avg_entry_price="68.00",
    )
    sdk.list_futures_positions = MagicMock(
        return_value=_FakeObj(positions=[position])
    )
    sdk.list_orders = MagicMock(return_value=_FakeObj(orders=[]))
    sdk.create_order = MagicMock(
        return_value=_FakeObj(
            order_id="order-123",
            success_response=_FakeObj(order_id="order-123"),
        )
    )
    cancel_result = _FakeObj(success=True, order_id="order-123")
    sdk.cancel_orders = MagicMock(
        return_value=_FakeObj(results=[cancel_result])
    )
    sdk.edit_order = MagicMock(
        return_value=_FakeObj(order_id="order-123-edited")
    )
    sdk.get_order = MagicMock(
        return_value=_FakeObj(
            order=_FakeObj(order_id="order-123", status="OPEN")
        )
    )
    sdk.get_product = MagicMock(return_value={
        "product_id": "CL-28MAR26-CDE",
        "quote_increment": "0.01",
    })
    sdk.get_product_book = MagicMock(return_value=_FakeObj(
        pricebook=_FakeObj(
            product_id="CL-28MAR26-CDE",
            bids=[_FakeObj(price="68.40", size="5")],
            asks=[_FakeObj(price="68.60", size="3")],
        ),
        last="68.50",
        mid_market="68.50",
        spread_bps="2.92",
        spread_absolute="0.20",
    ))
    sdk.get_best_bid_ask = MagicMock(return_value=_FakeObj(
        pricebooks=[
            _FakeObj(
                product_id="CL-28MAR26-CDE",
                bids=[_FakeObj(price="68.40", size="5")],
                asks=[_FakeObj(price="68.60", size="3")],
            ),
        ]
    ))
    sdk.get_futures_balance_summary = MagicMock(
        return_value=_FakeObj(
            balance_summary=_FakeObj(futures_buying_power="5000.00")
        )
    )
    return sdk


@pytest.fixture
def live_client(api_config, mock_sdk):
    """Client with mocked SDK for non-dry-run tests."""
    client = CoinbaseClient(api_config, dry_run=False)
    client._sdk_client = mock_sdk
    return client


class TestDryRun:
    """Dry-run mode: no network calls for mutating operations."""

    @pytest.mark.asyncio
    async def test_create_limit_order_dry_run(self, dry_run_client):
        oid = await dry_run_client.create_limit_order(
            "CL-28MAR26-CDE", "SELL", "1", "69.50",
        )
        assert oid.startswith("dry-run-")

    @pytest.mark.asyncio
    async def test_create_stop_limit_order_dry_run(self, dry_run_client):
        oid = await dry_run_client.create_stop_limit_order(
            "CL-28MAR26-CDE", "SELL", "1", "67.20", "67.15",
        )
        assert oid.startswith("dry-run-")

    @pytest.mark.asyncio
    async def test_cancel_order_dry_run(self, dry_run_client):
        result = await dry_run_client.cancel_order("order-123")
        assert result is True

    @pytest.mark.asyncio
    async def test_cancel_orders_dry_run(self, dry_run_client):
        result = await dry_run_client.cancel_orders(["o1", "o2"])
        assert len(result) == 2
        assert all(r["success"] for r in result)

    @pytest.mark.asyncio
    async def test_cancel_orders_empty_list(self, dry_run_client):
        result = await dry_run_client.cancel_orders([])
        assert result == []

    @pytest.mark.asyncio
    async def test_edit_order_dry_run(self, dry_run_client):
        oid = await dry_run_client.edit_order("order-123", "70.00")
        assert oid == "order-123"


class TestListPositions:
    """Tests for position listing."""

    @pytest.mark.asyncio
    async def test_list_positions(self, live_client):
        positions = await live_client.list_positions()
        assert len(positions) == 1
        assert positions[0]["product_id"] == "CL-28MAR26-CDE"

    @pytest.mark.asyncio
    async def test_list_positions_empty(self, live_client, mock_sdk):
        mock_sdk.list_futures_positions.return_value = _FakeObj(positions=None)
        positions = await live_client.list_positions()
        assert positions == []

    @pytest.mark.asyncio
    async def test_list_positions_null_string(self, live_client, mock_sdk):
        mock_sdk.list_futures_positions.return_value = _FakeObj(positions="null")
        positions = await live_client.list_positions()
        assert positions == []

    @pytest.mark.asyncio
    async def test_list_positions_single_dict(self, live_client, mock_sdk):
        mock_sdk.list_futures_positions.return_value = {"positions": {
            "product_id": "CL-28MAR26-CDE", "side": "LONG",
        }}
        positions = await live_client.list_positions()
        assert len(positions) == 1


class TestOrderOperations:
    """Tests for order creation and management."""

    @pytest.mark.asyncio
    async def test_create_limit_order(self, live_client, mock_sdk):
        oid = await live_client.create_limit_order(
            "CL-28MAR26-CDE", "SELL", "1", "69.50",
        )
        assert oid == "order-123"
        mock_sdk.create_order.assert_called_once()

    @pytest.mark.asyncio
    async def test_create_stop_limit_order(self, live_client, mock_sdk):
        oid = await live_client.create_stop_limit_order(
            "CL-28MAR26-CDE", "SELL", "1", "67.20", "67.15",
        )
        assert oid == "order-123"
        call_kwargs = mock_sdk.create_order.call_args
        config = call_kwargs.kwargs.get("order_configuration", {})
        assert "stop_limit_stop_limit_gtc" in config

    @pytest.mark.asyncio
    async def test_cancel_order(self, live_client):
        result = await live_client.cancel_order("order-123")
        assert result is True

    @pytest.mark.asyncio
    async def test_edit_order(self, live_client, mock_sdk):
        oid = await live_client.edit_order("order-123", "70.00")
        assert oid == "order-123-edited"

    @pytest.mark.asyncio
    async def test_list_open_orders(self, live_client):
        orders = await live_client.list_open_orders("CL-28MAR26-CDE")
        assert isinstance(orders, list)

    @pytest.mark.asyncio
    async def test_get_order(self, live_client):
        order = await live_client.get_order("order-123")
        assert order is not None


class TestProductInfo:
    """Tests for product/contract spec retrieval."""

    @pytest.mark.asyncio
    async def test_get_product(self, live_client):
        product = await live_client.get_product("CL-28MAR26-CDE")
        assert product["product_id"] == "CL-28MAR26-CDE"

    @pytest.mark.asyncio
    async def test_get_product_book(self, live_client):
        """get_product_book returns bid/ask/last from order book."""
        book = await live_client.get_product_book("CL-28MAR26-CDE")
        assert isinstance(book, dict)
        pricebook = book.get("pricebook", {})
        assert pricebook["product_id"] == "CL-28MAR26-CDE"
        assert len(pricebook["bids"]) == 1
        assert pricebook["bids"][0]["price"] == "68.40"
        assert len(pricebook["asks"]) == 1
        assert pricebook["asks"][0]["price"] == "68.60"
        assert book["last"] == "68.50"

    @pytest.mark.asyncio
    async def test_get_product_book_empty(self, live_client, mock_sdk):
        """get_product_book returns empty dict when SDK returns None."""
        mock_sdk.get_product_book.return_value = None
        book = await live_client.get_product_book("CL-UNKNOWN")
        assert book == {}

    @pytest.mark.asyncio
    async def test_get_best_bid_ask(self, live_client):
        """get_best_bid_ask returns pricebooks for multiple products."""
        result = await live_client.get_best_bid_ask(["CL-28MAR26-CDE"])
        assert isinstance(result, dict)
        pricebooks = result.get("pricebooks", [])
        assert len(pricebooks) == 1
        assert pricebooks[0]["product_id"] == "CL-28MAR26-CDE"

    @pytest.mark.asyncio
    async def test_get_best_bid_ask_empty(self, live_client, mock_sdk):
        """get_best_bid_ask returns empty dict when SDK returns None."""
        mock_sdk.get_best_bid_ask.return_value = None
        result = await live_client.get_best_bid_ask(["CL-UNKNOWN"])
        assert result == {}


class TestErrorHandling:
    """Tests for error cases."""

    @pytest.mark.asyncio
    async def test_require_sdk_raises(self):
        config = CoinbaseApiConfig()
        client = CoinbaseClient(config)
        with pytest.raises(CoinbaseAPIError, match="not initialized"):
            await client.list_positions()

    @pytest.mark.asyncio
    async def test_sdk_error_raises_coinbase_error(self, live_client, mock_sdk):
        mock_sdk.list_futures_positions.side_effect = Exception("connection refused")
        with pytest.raises(CoinbaseAPIError, match="connection refused"):
            await live_client.list_positions()

    @pytest.mark.asyncio
    async def test_extract_order_id_missing(self, live_client, mock_sdk):
        mock_sdk.create_order.return_value = {"unexpected": "format"}
        with pytest.raises(CoinbaseAPIError, match="Cannot extract order_id"):
            await live_client.create_limit_order("CL-28MAR26-CDE", "SELL", "1", "69.50")


class TestNormalization:
    """Tests for response normalization edge cases."""

    def test_normalize_positions_none_result(self):
        assert CoinbaseClient._normalize_positions(None) == []

    def test_normalize_positions_dict_wrapping(self):
        result = {"positions": {"product_id": "CL-28MAR26-CDE"}}
        positions = CoinbaseClient._normalize_positions(result)
        assert len(positions) == 1

    def test_normalize_orders_none(self):
        assert CoinbaseClient._normalize_orders(None) == []

    def test_normalize_single_none(self):
        assert CoinbaseClient._normalize_single(None, "key") is None

    def test_extract_cancel_results_none(self):
        assert CoinbaseClient._extract_cancel_results(None) == []
