"""Tests for RestPriceSource — REST polling price backend."""

import asyncio

import pytest
from unittest.mock import AsyncMock, MagicMock

from guardian.price_source import PriceUpdate
from guardian.rest_price_source import RestPriceSource


@pytest.fixture
def mock_client():
    """Mock TradierClient with get_quotes."""
    client = MagicMock()
    client.get_quotes = AsyncMock(return_value={})
    return client


@pytest.fixture
def source(mock_client):
    """RestPriceSource with short poll interval for testing."""
    return RestPriceSource(mock_client, poll_interval=0.05)


class TestSubscription:
    def test_subscribe_adds_symbols(self, source):
        source.subscribe({"SPY260301C00610000"})
        assert "SPY260301C00610000" in source._symbols

    def test_subscribe_multiple(self, source):
        source.subscribe({"SYM1", "SYM2"})
        assert source._symbols == {"SYM1", "SYM2"}

    def test_unsubscribe_removes_symbols(self, source):
        source.subscribe({"SYM1", "SYM2"})
        source.unsubscribe({"SYM1"})
        assert source._symbols == {"SYM2"}

    def test_unsubscribe_nonexistent_no_error(self, source):
        source.unsubscribe({"NONEXISTENT"})
        assert source._symbols == set()


class TestCallback:
    def test_set_callback(self, source):
        cb = MagicMock()
        source.set_callback(cb)
        assert source._callback is cb


class TestPollOnce:
    @pytest.mark.asyncio
    async def test_poll_calls_get_quotes(self, source, mock_client):
        mock_client.get_quotes.return_value = {
            "SPY260301C00610000": {"symbol": "SPY260301C00610000", "last": 3.50, "bid": 3.40, "ask": 3.60},
        }
        cb = MagicMock()
        source.set_callback(cb)
        source.subscribe({"SPY260301C00610000"})

        await source._poll_once()

        mock_client.get_quotes.assert_called_once_with(["SPY260301C00610000"])
        cb.assert_called_once()
        updates = cb.call_args[0][0]
        assert "SPY260301C00610000" in updates
        assert updates["SPY260301C00610000"].price == 3.50
        assert updates["SPY260301C00610000"].bid == 3.40

    @pytest.mark.asyncio
    async def test_poll_skips_when_no_symbols(self, source, mock_client):
        cb = MagicMock()
        source.set_callback(cb)
        # No symbols subscribed

        await source._poll_once()

        mock_client.get_quotes.assert_not_called()
        cb.assert_not_called()

    @pytest.mark.asyncio
    async def test_poll_skips_when_no_callback(self, source, mock_client):
        source.subscribe({"SPY260301C00610000"})
        # No callback set

        await source._poll_once()

        mock_client.get_quotes.assert_not_called()

    @pytest.mark.asyncio
    async def test_poll_filters_quotes_without_last(self, source, mock_client):
        """Symbols that return no 'last' price are omitted from updates."""
        mock_client.get_quotes.return_value = {
            "GOOD": {"symbol": "GOOD", "last": 5.0, "bid": 4.9, "ask": 5.1},
            "BAD": {"symbol": "BAD", "bid": 1.0, "ask": 1.1},  # no last
        }
        cb = MagicMock()
        source.set_callback(cb)
        source.subscribe({"GOOD", "BAD"})

        await source._poll_once()

        updates = cb.call_args[0][0]
        assert "GOOD" in updates
        assert "BAD" not in updates

    @pytest.mark.asyncio
    async def test_poll_returns_price_update_objects(self, source, mock_client):
        mock_client.get_quotes.return_value = {
            "SYM1": {"symbol": "SYM1", "last": 2.0, "bid": 1.9, "ask": 2.1},
        }
        cb = MagicMock()
        source.set_callback(cb)
        source.subscribe({"SYM1"})

        await source._poll_once()

        updates = cb.call_args[0][0]
        update = updates["SYM1"]
        assert isinstance(update, PriceUpdate)
        assert update.symbol == "SYM1"
        assert update.price == 2.0

    @pytest.mark.asyncio
    async def test_poll_empty_response(self, source, mock_client):
        """Empty quotes response doesn't invoke callback."""
        mock_client.get_quotes.return_value = {}
        cb = MagicMock()
        source.set_callback(cb)
        source.subscribe({"SYM1"})

        await source._poll_once()

        cb.assert_not_called()


class TestStartStop:
    @pytest.mark.asyncio
    async def test_start_creates_task(self, source):
        cb = MagicMock()
        source.set_callback(cb)
        await source.start()
        assert source._task is not None
        assert source._running is True
        await source.stop()

    @pytest.mark.asyncio
    async def test_stop_cancels_task(self, source):
        cb = MagicMock()
        source.set_callback(cb)
        await source.start()
        await source.stop()
        assert source._running is False
        assert source._task is None

    @pytest.mark.asyncio
    async def test_start_is_idempotent(self, source):
        """Calling start twice doesn't create duplicate tasks."""
        cb = MagicMock()
        source.set_callback(cb)
        await source.start()
        task1 = source._task
        await source.start()
        task2 = source._task
        assert task1 is task2
        await source.stop()

    @pytest.mark.asyncio
    async def test_poll_loop_calls_api(self, source, mock_client):
        """Integration: start → poll → callback fires."""
        mock_client.get_quotes.return_value = {
            "SYM1": {"symbol": "SYM1", "last": 1.0},
        }
        received = []
        source.set_callback(lambda updates: received.append(updates))
        source.subscribe({"SYM1"})

        await source.start()
        # Let one poll cycle complete
        await asyncio.sleep(0.15)
        await source.stop()

        assert len(received) >= 1
        assert "SYM1" in received[0]
