"""Tests for WebSocketPriceSource — WebSocket streaming price backend."""

import asyncio
import json

import pytest
from unittest.mock import AsyncMock, MagicMock, patch

from guardian.price_source import PriceUpdate
from guardian.ws_price_source import WebSocketPriceSource


@pytest.fixture
def mock_client():
    """Mock TradierClient with create_market_session."""
    client = MagicMock()
    client.create_market_session = AsyncMock(return_value="test-session-id")
    return client


@pytest.fixture
def source(mock_client):
    """WebSocketPriceSource for testing."""
    return WebSocketPriceSource(mock_client, ws_url="wss://test.example.com")


class TestSubscription:
    def test_subscribe_adds_symbols(self, source):
        source.subscribe({"SYM1"})
        assert "SYM1" in source._symbols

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


class TestHandleMessage:
    def test_trade_event_triggers_callback(self, source):
        cb = MagicMock()
        source.set_callback(cb)
        source.subscribe({"AAPL"})

        source._handle_message({
            "type": "trade",
            "symbol": "AAPL",
            "price": 175.50,
            "bid": 175.40,
            "ask": 175.60,
        })

        cb.assert_called_once()
        updates = cb.call_args[0][0]
        assert "AAPL" in updates
        assert updates["AAPL"].price == 175.50
        assert isinstance(updates["AAPL"], PriceUpdate)

    def test_non_trade_event_ignored(self, source):
        cb = MagicMock()
        source.set_callback(cb)
        source.subscribe({"AAPL"})

        source._handle_message({"type": "quote", "symbol": "AAPL", "price": 175.50})

        cb.assert_not_called()

    def test_untracked_symbol_ignored(self, source):
        cb = MagicMock()
        source.set_callback(cb)
        source.subscribe({"AAPL"})

        source._handle_message({"type": "trade", "symbol": "MSFT", "price": 400.0})

        cb.assert_not_called()

    def test_missing_price_ignored(self, source):
        cb = MagicMock()
        source.set_callback(cb)
        source.subscribe({"AAPL"})

        source._handle_message({"type": "trade", "symbol": "AAPL"})

        cb.assert_not_called()

    def test_no_callback_set(self, source):
        """No callback → no crash."""
        source.subscribe({"AAPL"})
        source._handle_message({"type": "trade", "symbol": "AAPL", "price": 175.0})

    def test_missing_symbol_ignored(self, source):
        cb = MagicMock()
        source.set_callback(cb)
        source.subscribe({"AAPL"})

        source._handle_message({"type": "trade", "price": 175.0})

        cb.assert_not_called()


class TestStartStop:
    @pytest.mark.asyncio
    async def test_start_creates_task(self, source):
        # Patch the connect loop to avoid real WS connections
        source._connect_loop = AsyncMock()
        await source.start()
        assert source._running is True
        assert source._task is not None
        await source.stop()

    @pytest.mark.asyncio
    async def test_stop_sets_running_false(self, source):
        source._connect_loop = AsyncMock()
        await source.start()
        await source.stop()
        assert source._running is False

    @pytest.mark.asyncio
    async def test_start_is_idempotent(self, source):
        source._connect_loop = AsyncMock()
        await source.start()
        task1 = source._task
        await source.start()
        task2 = source._task
        assert task1 is task2
        await source.stop()


class TestReconnection:
    @pytest.mark.asyncio
    async def test_backoff_increases_on_failure(self, source, mock_client):
        """Verify exponential backoff on connection failures."""
        delays = []

        async def capture_delay(seconds):
            delays.append(seconds)
            if len(delays) >= 3:
                source._running = False

        source._reconnect_delay = capture_delay
        source._running = True
        source.subscribe({"SYM1"})

        mock_client.create_market_session.side_effect = ConnectionError("fail")

        await source._connect_loop()

        assert len(delays) == 3
        assert delays[0] == 2   # _INITIAL_BACKOFF
        assert delays[1] == 4   # doubled
        assert delays[2] == 8   # doubled again

    @pytest.mark.asyncio
    async def test_backoff_caps_at_max(self, source, mock_client):
        """Backoff should cap at _MAX_BACKOFF (30s)."""
        delays = []

        async def capture_delay(seconds):
            delays.append(seconds)
            if len(delays) >= 6:
                source._running = False

        source._reconnect_delay = capture_delay
        source._running = True
        source.subscribe({"SYM1"})
        mock_client.create_market_session.side_effect = ConnectionError("fail")

        await source._connect_loop()

        # 2, 4, 8, 16, 30, 30
        assert delays[-1] == 30
        assert delays[-2] == 30
