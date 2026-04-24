"""Tests for CoinbaseClient async wrapper."""

from unittest.mock import MagicMock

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
    sdk.list_futures_positions = MagicMock(return_value=_FakeObj(positions=[position]))
    sdk.list_orders = MagicMock(return_value=_FakeObj(orders=[]))
    sdk.create_order = MagicMock(
        return_value=_FakeObj(
            order_id="order-123",
            success_response=_FakeObj(order_id="order-123"),
        )
    )
    cancel_result = _FakeObj(success=True, order_id="order-123")
    sdk.cancel_orders = MagicMock(return_value=_FakeObj(results=[cancel_result]))
    sdk.edit_order = MagicMock(return_value=_FakeObj(order_id="order-123-edited"))
    sdk.get_order = MagicMock(
        return_value=_FakeObj(order=_FakeObj(order_id="order-123", status="OPEN"))
    )
    sdk.get_product = MagicMock(
        return_value={
            "product_id": "CL-28MAR26-CDE",
            "quote_increment": "0.01",
        }
    )
    sdk.get_product_book = MagicMock(
        return_value=_FakeObj(
            pricebook=_FakeObj(
                product_id="CL-28MAR26-CDE",
                bids=[_FakeObj(price="68.40", size="5")],
                asks=[_FakeObj(price="68.60", size="3")],
            ),
            last="68.50",
            mid_market="68.50",
            spread_bps="2.92",
            spread_absolute="0.20",
        )
    )
    sdk.get_best_bid_ask = MagicMock(
        return_value=_FakeObj(
            pricebooks=[
                _FakeObj(
                    product_id="CL-28MAR26-CDE",
                    bids=[_FakeObj(price="68.40", size="5")],
                    asks=[_FakeObj(price="68.60", size="3")],
                ),
            ]
        )
    )
    sdk.get_futures_balance_summary = MagicMock(
        return_value=_FakeObj(balance_summary=_FakeObj(futures_buying_power="5000.00"))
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
            "CL-28MAR26-CDE",
            "SELL",
            "1",
            "69.50",
        )
        assert oid.startswith("dry-run-")

    @pytest.mark.asyncio
    async def test_create_stop_limit_order_dry_run(self, dry_run_client):
        oid = await dry_run_client.create_stop_limit_order(
            "CL-28MAR26-CDE",
            "SELL",
            "1",
            "67.20",
            "67.15",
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
        mock_sdk.list_futures_positions.return_value = {
            "positions": {
                "product_id": "CL-28MAR26-CDE",
                "side": "LONG",
            }
        }
        positions = await live_client.list_positions()
        assert len(positions) == 1


class TestGetPosition:
    """Tests for get_position, including flat-position SDK bug."""

    @pytest.mark.asyncio
    async def test_get_position_exists(self, live_client, mock_sdk):
        sdk_position = _FakeObj(
            position=_FakeObj(product_id="SLR-28APR26-CDE", side="SHORT"),
        )
        mock_sdk.get_futures_position = MagicMock(return_value=sdk_position)
        result = await live_client.get_position("SLR-28APR26-CDE")
        assert result is not None
        assert result["product_id"] == "SLR-28APR26-CDE"

    @pytest.mark.asyncio
    async def test_get_position_flat_sdk_typeerror(self, live_client, mock_sdk):
        """Coinbase SDK throws TypeError when position is flat (None).

        FCMPosition(**None) -> 'argument after ** must be a mapping, not NoneType'.
        get_position must return None (not raise) so callers can detect flat.
        """
        mock_sdk.get_futures_position = MagicMock(
            side_effect=TypeError(
                "coinbase.rest.types.futures_types.FCMPosition() "
                "argument after ** must be a mapping, not NoneType"
            ),
        )
        result = await live_client.get_position("SLR-28APR26-CDE")
        assert result is None

    @pytest.mark.asyncio
    async def test_get_position_other_error_raises(self, live_client, mock_sdk):
        """Non-TypeError exceptions still propagate."""
        mock_sdk.get_futures_position = MagicMock(
            side_effect=Exception("connection refused"),
        )
        with pytest.raises(CoinbaseAPIError):
            await live_client.get_position("SLR-28APR26-CDE")


class TestOrderOperations:
    """Tests for order creation and management."""

    @pytest.mark.asyncio
    async def test_create_limit_order(self, live_client, mock_sdk):
        oid = await live_client.create_limit_order(
            "CL-28MAR26-CDE",
            "SELL",
            "1",
            "69.50",
        )
        assert oid == "order-123"
        mock_sdk.create_order.assert_called_once()

    @pytest.mark.asyncio
    async def test_create_stop_limit_order(self, live_client, mock_sdk):
        oid = await live_client.create_stop_limit_order(
            "CL-28MAR26-CDE",
            "SELL",
            "1",
            "67.20",
            "67.15",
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
    async def test_cancel_order_unknown_treated_as_terminal(self, live_client, mock_sdk):
        """UNKNOWN_CANCEL_ORDER means the order already filled/expired.

        Must return True so callers proceed to position verification
        rather than aborting the cancel-replace flow.
        """
        cancel_result = _FakeObj(
            success=False,
            order_id="order-456",
            failure_reason="UNKNOWN_CANCEL_ORDER",
        )
        mock_sdk.cancel_orders = MagicMock(
            return_value=_FakeObj(results=[cancel_result]),
        )
        result = await live_client.cancel_order("order-456")
        assert result is True

    @pytest.mark.asyncio
    async def test_cancel_order_unknown_error_not_treated_as_terminal(self, live_client, mock_sdk):
        """UNKNOWN_ERROR (transient) must NOT be treated as terminal.

        Only the exact UNKNOWN_CANCEL_ORDER reason indicates a terminal state.
        Broad substring matching on 'UNKNOWN' would mask real failures.
        """
        cancel_result = _FakeObj(
            success=False,
            order_id="order-789",
            failure_reason="UNKNOWN_ERROR",
        )
        mock_sdk.cancel_orders = MagicMock(
            return_value=_FakeObj(results=[cancel_result]),
        )
        result = await live_client.cancel_order("order-789")
        assert result is False

    @pytest.mark.asyncio
    async def test_cancel_order_real_failure_returns_false(self, live_client, mock_sdk):
        """Non-UNKNOWN failures still return False."""
        cancel_result = _FakeObj(
            success=False,
            order_id="order-789",
            failure_reason="INSUFFICIENT_FUNDS",
        )
        mock_sdk.cancel_orders = MagicMock(
            return_value=_FakeObj(results=[cancel_result]),
        )
        result = await live_client.cancel_order("order-789")
        assert result is False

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


class TestConnectionRecovery:
    """Tests for stale connection detection and SDK client recreation."""

    @pytest.mark.asyncio
    async def test_remote_disconnected_is_retryable(self, live_client, mock_sdk):
        """RemoteDisconnected errors trigger retries (not immediate failure)."""
        call_count = 0
        position = _FakeObj(
            product_id="GOL-27MAY26-CDE",
            side="LONG",
            number_of_contracts="1",
            current_price="4500.0",
            avg_entry_price="4490.0",
        )

        def fail_then_succeed(*args, **kwargs):
            nonlocal call_count
            call_count += 1
            if call_count <= 2:
                raise Exception(
                    "('Connection aborted.', RemoteDisconnected("
                    "'Remote end closed connection without response'))"
                )
            return _FakeObj(positions=[position])

        mock_sdk.list_futures_positions = MagicMock(side_effect=fail_then_succeed)
        result = await live_client.list_positions()
        assert len(result) == 1
        assert call_count == 3  # 2 failures + 1 success

    @pytest.mark.asyncio
    async def test_dns_failure_is_retryable(self, live_client, mock_sdk):
        """DNS resolution failures trigger retries."""
        call_count = 0
        position = _FakeObj(
            product_id="SLR-28APR26-CDE",
            side="SHORT",
            number_of_contracts="2",
            current_price="67.5",
            avg_entry_price="68.0",
        )

        def fail_then_succeed(*args, **kwargs):
            nonlocal call_count
            call_count += 1
            if call_count <= 1:
                raise Exception(
                    "Max retries exceeded with url: /api/v3/brokerage/cfm/positions "
                    "(Caused by NameResolutionError(\"Failed to resolve 'api.coinbase.com'\"))"
                )
            return _FakeObj(positions=[position])

        mock_sdk.list_futures_positions = MagicMock(side_effect=fail_then_succeed)
        result = await live_client.list_positions()
        assert len(result) == 1

    @pytest.mark.asyncio
    async def test_persistent_connection_error_triggers_recreation(self, api_config, mock_sdk):
        """When connection errors persist through all retries, SDK client is recreated."""
        client = CoinbaseClient(api_config, dry_run=False)
        client._sdk_client = mock_sdk

        # All retries fail with connection error
        mock_sdk.list_futures_positions = MagicMock(
            side_effect=Exception(
                "('Connection aborted.', RemoteDisconnected("
                "'Remote end closed connection without response'))"
            )
        )

        # Track _recreate_sdk calls
        recreate_called = False
        original_recreate = client._recreate_sdk

        async def mock_recreate():
            nonlocal recreate_called
            recreate_called = True
            # Simulate recreation: replace SDK with a fresh mock that works
            fresh_sdk = MagicMock()
            position = _FakeObj(
                product_id="GOL-27MAY26-CDE",
                side="LONG",
                number_of_contracts="1",
                current_price="4500.0",
                avg_entry_price="4490.0",
            )
            fresh_sdk.list_futures_positions = MagicMock(
                return_value=_FakeObj(positions=[position])
            )
            client._sdk_client = fresh_sdk

        client._recreate_sdk = mock_recreate

        result = await client.list_positions()
        assert recreate_called, "SDK client should have been recreated"
        assert len(result) == 1

    @pytest.mark.asyncio
    async def test_recreation_failure_raises(self, api_config, mock_sdk):
        """If SDK recreation also fails, the error propagates."""
        client = CoinbaseClient(api_config, dry_run=False)
        client._sdk_client = mock_sdk

        mock_sdk.list_futures_positions = MagicMock(
            side_effect=Exception("RemoteDisconnected: connection reset")
        )

        async def mock_recreate():
            # Simulate recreation, but the new client also fails
            fresh_sdk = MagicMock()
            fresh_sdk.list_futures_positions = MagicMock(
                side_effect=Exception("Still broken after recreation")
            )
            client._sdk_client = fresh_sdk

        client._recreate_sdk = mock_recreate

        with pytest.raises(CoinbaseAPIError, match="after client recreation"):
            await client.list_positions()

    @pytest.mark.asyncio
    async def test_non_connection_error_not_retried_as_connection(self, live_client, mock_sdk):
        """Non-connection errors should NOT trigger SDK recreation."""
        mock_sdk.list_futures_positions = MagicMock(side_effect=Exception("invalid JSON response"))

        with pytest.raises(CoinbaseAPIError, match="invalid JSON response"):
            await live_client.list_positions()

    def test_is_connection_error_detection(self):
        """Verify all expected connection error patterns are detected."""
        assert CoinbaseClient._is_connection_error("RemoteDisconnected: closed")
        assert CoinbaseClient._is_connection_error("Connection aborted.")
        assert CoinbaseClient._is_connection_error("NameResolutionError: Failed to resolve")
        assert CoinbaseClient._is_connection_error("getaddrinfo failed")
        assert CoinbaseClient._is_connection_error("Max retries exceeded with url")
        assert CoinbaseClient._is_connection_error("NewConnectionError")
        assert CoinbaseClient._is_connection_error("ConnectionRefusedError")
        # Non-connection errors
        assert not CoinbaseClient._is_connection_error("invalid JSON")
        assert not CoinbaseClient._is_connection_error("INSUFFICIENT_FUNDS")
        assert not CoinbaseClient._is_connection_error("timeout")

    def test_classify_connection_error(self):
        """Stale-pool errors and network-down errors must be classified separately."""
        # Stale-pool (recreation should help)
        assert CoinbaseClient._classify_connection_error("RemoteDisconnected") == "stale_pool"
        assert CoinbaseClient._classify_connection_error("Connection aborted.") == "stale_pool"
        assert CoinbaseClient._classify_connection_error("NewConnectionError") == "stale_pool"
        assert (
            CoinbaseClient._classify_connection_error("Max retries exceeded with url")
            == "stale_pool"
        )

        # Network-down (recreation does NOT help -- same resolver)
        assert (
            CoinbaseClient._classify_connection_error("NameResolutionError: Failed to resolve")
            == "network_down"
        )
        assert CoinbaseClient._classify_connection_error("getaddrinfo failed") == "network_down"
        assert CoinbaseClient._classify_connection_error("ConnectionRefusedError") == "network_down"

        # DNS wrapped in "Max retries exceeded" must still classify as network_down
        # (this is what the 2026-04-19 outage actually looked like).
        wrapped = (
            "HTTPSConnectionPool(...): Max retries exceeded with url: ... "
            "(Caused by NameResolutionError(\"Failed to resolve 'api.coinbase.com'\"))"
        )
        assert CoinbaseClient._classify_connection_error(wrapped) == "network_down"

        # Not a connection error
        assert CoinbaseClient._classify_connection_error("invalid JSON") is None
        assert CoinbaseClient._classify_connection_error("INSUFFICIENT_FUNDS") is None

    @pytest.mark.asyncio
    async def test_network_down_does_not_recreate(self, api_config, mock_sdk):
        """DNS/network-down errors must NOT trigger SDK recreation."""
        client = CoinbaseClient(api_config, dry_run=False)
        client._sdk_client = mock_sdk

        mock_sdk.list_futures_positions = MagicMock(
            side_effect=Exception(
                "HTTPSConnectionPool(host='api.coinbase.com', port=443): "
                "Max retries exceeded with url: /api/v3/brokerage/cfm/positions "
                "(Caused by NameResolutionError(\"Failed to resolve 'api.coinbase.com' "
                '([Errno 11001] getaddrinfo failed)"))'
            )
        )

        recreate_called = False

        async def spy_recreate():
            nonlocal recreate_called
            recreate_called = True

        client._recreate_sdk = spy_recreate

        with pytest.raises(CoinbaseAPIError, match="after .* retries"):
            await client.list_positions()
        assert not recreate_called, "Network-down errors must not recreate the SDK"

    @pytest.mark.asyncio
    async def test_concurrent_recreation_only_creates_one_client(self, api_config, mock_sdk):
        """Two concurrent tasks hitting _recreate_sdk must share one fresh client."""
        import asyncio

        client = CoinbaseClient(api_config, dry_run=False)
        client._sdk_client = mock_sdk

        init_calls = 0

        async def counting_init():
            nonlocal init_calls
            init_calls += 1
            # Simulate some await-work so the second task can enter the lock
            await asyncio.sleep(0.01)
            client._sdk_client = MagicMock()

        client._init_sdk = counting_init

        # Fire both tasks concurrently; both see the same stale client.
        await asyncio.gather(client._recreate_sdk(), client._recreate_sdk())

        assert init_calls == 1, (
            f"Expected exactly one _init_sdk call under the lock, got {init_calls}"
        )
