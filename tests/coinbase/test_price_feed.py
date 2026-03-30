"""Tests for CoinbasePriceFeed -- subscription, polling, price extraction, lifecycle."""

import asyncio
from unittest.mock import AsyncMock, MagicMock

import pytest

from guardian.coinbase.client import CoinbaseAPIError
from guardian.coinbase.price_feed import CoinbasePriceFeed, FuturesPriceUpdate


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _book_response(
    product_id: str = "CL-28MAR26-CDE",
    bid: str | None = None,
    ask: str | None = None,
    last: str | None = None,
    bid_size: str = "5",
    ask_size: str = "3",
) -> dict:
    """Build a product_book response dict matching the Coinbase API shape."""
    bids = [{"price": bid, "size": bid_size}] if bid else []
    asks = [{"price": ask, "size": ask_size}] if ask else []
    result = {
        "pricebook": {
            "product_id": product_id,
            "bids": bids,
            "asks": asks,
        },
    }
    if last is not None:
        result["last"] = last
    return result


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
def mock_client():
    client = MagicMock()
    client.get_product_book = AsyncMock(
        return_value=_book_response(bid="68.40", ask="68.60", last="68.50")
    )
    return client


@pytest.fixture
def price_feed(mock_client):
    return CoinbasePriceFeed(client=mock_client, poll_interval=0.1)


# ---------------------------------------------------------------------------
# Subscription management
# ---------------------------------------------------------------------------


def test_subscribe_adds_products(price_feed):
    """subscribe() adds product IDs to the internal subscriptions set."""
    price_feed.subscribe({"CL-28MAR26-CDE", "GC-28MAR26-CDE"})
    assert price_feed._subscriptions == {"CL-28MAR26-CDE", "GC-28MAR26-CDE"}


def test_unsubscribe_removes_products(price_feed):
    """unsubscribe() removes product IDs from the subscriptions set."""
    price_feed.subscribe({"CL-28MAR26-CDE", "GC-28MAR26-CDE", "SI-28MAR26-CDE"})
    price_feed.unsubscribe({"GC-28MAR26-CDE"})
    assert price_feed._subscriptions == {"CL-28MAR26-CDE", "SI-28MAR26-CDE"}


def test_subscribe_multiple_calls_merge(price_feed):
    """Multiple subscribe() calls merge into a single set (no duplicates)."""
    price_feed.subscribe({"CL-28MAR26-CDE"})
    price_feed.subscribe({"CL-28MAR26-CDE", "GC-28MAR26-CDE"})
    assert price_feed._subscriptions == {"CL-28MAR26-CDE", "GC-28MAR26-CDE"}


# ---------------------------------------------------------------------------
# Poll cycle
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_poll_once_invokes_callback(price_feed, mock_client):
    """Happy path: client returns price, callback receives FuturesPriceUpdate."""
    received = {}

    def callback(updates):
        received.update(updates)

    price_feed.set_callback(callback)
    price_feed.subscribe({"CL-28MAR26-CDE"})
    await price_feed._poll_once()

    assert "CL-28MAR26-CDE" in received
    update = received["CL-28MAR26-CDE"]
    assert isinstance(update, FuturesPriceUpdate)
    assert update.price == 68.50
    assert update.bid == 68.40
    assert update.ask == 68.60
    assert update.last == 68.50
    assert update.product_id == "CL-28MAR26-CDE"


@pytest.mark.asyncio
async def test_poll_once_no_subscriptions_skips(price_feed):
    """Empty subscriptions set means callback is never called."""
    called = False

    def callback(updates):
        nonlocal called
        called = True

    price_feed.set_callback(callback)
    # No subscribe() call -- subscriptions empty
    await price_feed._poll_once()

    assert called is False


@pytest.mark.asyncio
async def test_poll_once_no_callback_skips(price_feed):
    """No callback registered -- poll completes without error."""
    price_feed.subscribe({"CL-28MAR26-CDE"})
    # No set_callback() call
    await price_feed._poll_once()
    # Should not raise


@pytest.mark.asyncio
async def test_poll_once_api_error_skips_product(price_feed, mock_client):
    """One product raises CoinbaseAPIError; the other still delivers."""

    async def side_effect(product_id, limit=1):
        if product_id == "CL-BAD":
            raise CoinbaseAPIError(500, "server error")
        return _book_response(product_id=product_id, bid="68.40", ask="68.60", last="68.50")

    mock_client.get_product_book = AsyncMock(side_effect=side_effect)

    received = {}

    def callback(updates):
        received.update(updates)

    price_feed.set_callback(callback)
    price_feed.subscribe({"CL-BAD", "GC-28MAR26-CDE"})
    await price_feed._poll_once()

    # The failing product should be absent; the good one should be present
    assert "CL-BAD" not in received
    assert "GC-28MAR26-CDE" in received
    assert received["GC-28MAR26-CDE"].price == 68.50


# ---------------------------------------------------------------------------
# Price extraction from product book
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_fetch_price_extracts_bid_ask_from_book(price_feed, mock_client):
    """Product book with bid, ask, and last populates all fields correctly."""
    mock_client.get_product_book = AsyncMock(
        return_value=_book_response(bid="4577.3", ask="4577.7", last="4577.5")
    )
    result = await price_feed._fetch_price("GOL-27MAY26-CDE")
    assert result["bid"] == 4577.3
    assert result["ask"] == 4577.7
    assert result["last"] == 4577.5
    assert result["price"] == 4577.5  # last takes priority


@pytest.mark.asyncio
async def test_fetch_price_falls_back_to_mid_when_no_last(price_feed, mock_client):
    """When 'last' is absent, price falls back to mid of bid/ask."""
    mock_client.get_product_book = AsyncMock(
        return_value=_book_response(bid="71.485", ask="71.535")
    )
    result = await price_feed._fetch_price("SLR-28APR26-CDE")
    assert result["bid"] == 71.485
    assert result["ask"] == 71.535
    assert result["last"] is None
    assert result["price"] == pytest.approx(71.51)


@pytest.mark.asyncio
async def test_fetch_price_handles_empty_book(price_feed, mock_client):
    """Empty bids and asks with no last returns None."""
    mock_client.get_product_book = AsyncMock(
        return_value=_book_response()  # no bid, ask, or last
    )
    result = await price_feed._fetch_price("CL-28MAR26-CDE")
    assert result is None


@pytest.mark.asyncio
async def test_fetch_price_bid_only(price_feed, mock_client):
    """Only bid available -- price uses bid."""
    mock_client.get_product_book = AsyncMock(
        return_value=_book_response(bid="68.50")
    )
    result = await price_feed._fetch_price("CL-28MAR26-CDE")
    assert result["bid"] == 68.50
    assert result["ask"] is None
    assert result["last"] is None
    assert result["price"] == 68.50


@pytest.mark.asyncio
async def test_fetch_price_ask_only(price_feed, mock_client):
    """Only ask available -- price uses ask."""
    mock_client.get_product_book = AsyncMock(
        return_value=_book_response(ask="69.00")
    )
    result = await price_feed._fetch_price("CL-28MAR26-CDE")
    assert result["bid"] is None
    assert result["ask"] == 69.00
    assert result["last"] is None
    assert result["price"] == 69.00


@pytest.mark.asyncio
async def test_fetch_price_last_only(price_feed, mock_client):
    """Only last available (no bid/ask in book)."""
    mock_client.get_product_book = AsyncMock(
        return_value=_book_response(last="68.50")
    )
    result = await price_feed._fetch_price("CL-28MAR26-CDE")
    assert result["bid"] is None
    assert result["ask"] is None
    assert result["last"] == 68.50
    assert result["price"] == 68.50


@pytest.mark.asyncio
async def test_fetch_price_empty_response(price_feed, mock_client):
    """Client returns empty dict -- fetch returns None."""
    mock_client.get_product_book = AsyncMock(return_value={})
    result = await price_feed._fetch_price("CL-28MAR26-CDE")
    assert result is None


@pytest.mark.asyncio
async def test_fetch_price_none_response(price_feed, mock_client):
    """Client returns None -- fetch returns None."""
    mock_client.get_product_book = AsyncMock(return_value=None)
    result = await price_feed._fetch_price("CL-28MAR26-CDE")
    assert result is None


@pytest.mark.asyncio
async def test_fetch_price_api_error_returns_none(price_feed, mock_client):
    """CoinbaseAPIError is caught and returns None."""
    mock_client.get_product_book = AsyncMock(
        side_effect=CoinbaseAPIError(500, "internal error")
    )
    result = await price_feed._fetch_price("CL-28MAR26-CDE")
    assert result is None


@pytest.mark.asyncio
async def test_fetch_price_value_error_returns_none(price_feed, mock_client):
    """Invalid price string (non-numeric) returns None."""
    mock_client.get_product_book = AsyncMock(
        return_value={
            "pricebook": {
                "product_id": "CL-28MAR26-CDE",
                "bids": [{"price": "not-a-number", "size": "1"}],
                "asks": [],
            },
        }
    )
    result = await price_feed._fetch_price("CL-28MAR26-CDE")
    assert result is None


@pytest.mark.asyncio
async def test_fetch_price_empty_string_prices_ignored(price_feed, mock_client):
    """Empty string prices in book entries are treated as absent."""
    mock_client.get_product_book = AsyncMock(
        return_value={
            "pricebook": {
                "product_id": "CL-28MAR26-CDE",
                "bids": [{"price": "", "size": "1"}],
                "asks": [{"price": "  ", "size": "1"}],
            },
            "last": "68.50",
        }
    )
    result = await price_feed._fetch_price("CL-28MAR26-CDE")
    assert result["bid"] is None
    assert result["ask"] is None
    assert result["last"] == 68.50
    assert result["price"] == 68.50


# ---------------------------------------------------------------------------
# Lifecycle
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_start_stop_lifecycle(price_feed):
    """start() creates the poll task; stop() cancels and clears it."""
    await price_feed.start()
    assert price_feed._running is True
    assert price_feed._task is not None
    assert not price_feed._task.done()

    await price_feed.stop()
    assert price_feed._running is False
    assert price_feed._task is None
