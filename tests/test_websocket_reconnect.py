"""Tests for WebSocket reconnection behavior in AccountMonitor.

Covers: reconnection after disconnect, exponential backoff, backoff
reset on success, session creation failures, health check integration.
"""

import asyncio
import contextlib
import json
from unittest.mock import AsyncMock, MagicMock

import pytest
import websockets

from guardian.account_monitor import AccountMonitor, _INITIAL_BACKOFF, _MAX_BACKOFF
from guardian.config import GuardianConfig, TradierConfig


# -- Fixtures and helpers ----------------------------------------------------

FILL_EVENT = {
    "id": 12345,
    "event": "order",
    "status": "filled",
    "symbol": "SPY",
    "avg_fill_price": 5.00,
    "exec_quantity": 1.0,
}


class ReconnectableWSServer:
    """Mock WS server that dispatches connections to a sequence of handlers."""

    def __init__(self):
        self.connection_handlers: list = []
        self.connection_count = 0
        self._server = None
        self.port: int = 0

    async def _dispatch(self, websocket):
        idx = self.connection_count
        self.connection_count += 1
        if idx < len(self.connection_handlers):
            await self.connection_handlers[idx](websocket)
        else:
            # Default: accept subscription then close
            await websocket.recv()

    async def start(self):
        self._server = await websockets.serve(self._dispatch, "localhost", 0)
        self.port = self._server.sockets[0].getsockname()[1]

    async def stop(self):
        if self._server:
            self._server.close()
            await self._server.wait_closed()

    @property
    def url(self) -> str:
        return f"ws://localhost:{self.port}"


@pytest.fixture
async def ws_server():
    server = ReconnectableWSServer()
    await server.start()
    yield server
    await server.stop()


class FakeTradierClient:
    """Stub client with configurable session creation failures.

    Args:
        fail_on_calls: 1-indexed set of call numbers that should raise.
    """

    def __init__(self, fail_on_calls: set[int] | None = None):
        self.session_calls = 0
        self._fail_on = fail_on_calls or set()

    async def create_account_session(self) -> str:
        self.session_calls += 1
        if self.session_calls in self._fail_on:
            raise ConnectionError(
                f"session creation failed (call {self.session_calls})"
            )
        return f"session-{self.session_calls}"


def _make_config(ws_url: str) -> GuardianConfig:
    tradier = TradierConfig(
        api_token="test-token",
        account_id="TEST123",
        sandbox=False,
        ws_url=ws_url,
    )
    return GuardianConfig(tradier=tradier)


async def _send_fill_handler(ws, fill_id: int = 12345):
    """Standard handler: accept subscription, send one fill, let server close.

    No asyncio.sleep here -- websockets guarantees message ordering, so the
    fill arrives before the close frame. Avoiding sleep also prevents
    interference when asyncio.sleep is globally patched in backoff tests.
    """
    await ws.recv()
    await ws.send(json.dumps({**FILL_EVENT, "id": fill_id}))


async def _run_until_done(monitor, done_event, timeout=10.0):
    """Run monitor in background, wait for done_event, then stop cleanly."""
    task = asyncio.create_task(monitor._connect_and_listen())
    try:
        await asyncio.wait_for(done_event.wait(), timeout=timeout)
    finally:
        monitor._running = False
        with contextlib.suppress(asyncio.TimeoutError, asyncio.CancelledError):
            await asyncio.wait_for(task, timeout=2.0)
        if not task.done():
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task


# -- Reconnection tests ------------------------------------------------------


class TestWebSocketReconnection:

    async def test_reconnects_after_server_close(self, ws_server):
        """Monitor reconnects after clean server close and processes
        events on both connections."""
        fills = []
        done = asyncio.Event()

        async def on_fill(event):
            fills.append(event)
            if len(fills) >= 2:
                done.set()

        ws_server.connection_handlers = [
            lambda ws: _send_fill_handler(ws, fill_id=1),
            lambda ws: _send_fill_handler(ws, fill_id=2),
        ]

        config = _make_config(ws_server.url)
        client = FakeTradierClient()
        monitor = AccountMonitor(config, client, on_fill)
        monitor._running = True
        monitor._reconnect_delay = AsyncMock()

        await _run_until_done(monitor, done)

        assert len(fills) == 2
        assert fills[0]["id"] == 1
        assert fills[1]["id"] == 2

    async def test_new_session_created_each_reconnect(self, ws_server):
        """Each reconnection creates a fresh streaming session."""
        fills = []
        done = asyncio.Event()

        async def on_fill(event):
            fills.append(event)
            if len(fills) >= 3:
                done.set()

        ws_server.connection_handlers = [
            lambda ws, fid=i: _send_fill_handler(ws, fill_id=fid)
            for i in range(3)
        ]

        config = _make_config(ws_server.url)
        client = FakeTradierClient()
        monitor = AccountMonitor(config, client, on_fill)
        monitor._running = True
        monitor._reconnect_delay = AsyncMock()

        await _run_until_done(monitor, done)

        assert client.session_calls == 3
        assert [f["id"] for f in fills] == [0, 1, 2]

    async def test_session_creation_failure_retries(self, ws_server):
        """Monitor retries after session creation failures then processes
        events once connected."""
        fills = []
        done = asyncio.Event()

        async def on_fill(event):
            fills.append(event)
            done.set()

        ws_server.connection_handlers = [
            lambda ws: _send_fill_handler(ws, fill_id=99),
        ]

        config = _make_config(ws_server.url)
        # First 2 calls fail, 3rd succeeds
        client = FakeTradierClient(fail_on_calls={1, 2})
        monitor = AccountMonitor(config, client, on_fill)
        monitor._running = True
        monitor._reconnect_delay = AsyncMock()

        await _run_until_done(monitor, done)

        assert client.session_calls == 3
        assert len(fills) == 1
        assert fills[0]["id"] == 99


# -- Backoff tests -----------------------------------------------------------


class TestBackoffBehavior:

    async def test_backoff_doubles_on_repeated_failures(self):
        """Consecutive session creation failures double the sleep duration."""
        config = _make_config("ws://localhost:1")
        client = FakeTradierClient(fail_on_calls={1, 2, 3, 4, 5})
        monitor = AccountMonitor(config, client, AsyncMock())
        monitor._running = True

        sleep_durations = []

        async def recording_delay(seconds):
            sleep_durations.append(seconds)
            if len(sleep_durations) >= 5:
                monitor._running = False

        monitor._reconnect_delay = recording_delay

        await asyncio.wait_for(monitor._connect_and_listen(), timeout=5.0)

        assert sleep_durations[0] == _INITIAL_BACKOFF       # 5
        assert sleep_durations[1] == _INITIAL_BACKOFF * 2   # 10
        assert sleep_durations[2] == _INITIAL_BACKOFF * 4   # 20
        assert sleep_durations[3] == _INITIAL_BACKOFF * 8   # 40
        assert sleep_durations[4] == _MAX_BACKOFF           # 60 (capped)

    async def test_backoff_caps_at_max(self):
        """Backoff never exceeds _MAX_BACKOFF regardless of failure count."""
        config = _make_config("ws://localhost:1")
        client = FakeTradierClient(fail_on_calls=set(range(1, 20)))
        monitor = AccountMonitor(config, client, AsyncMock())
        monitor._running = True

        sleep_durations = []

        async def recording_delay(seconds):
            sleep_durations.append(seconds)
            if len(sleep_durations) >= 10:
                monitor._running = False

        monitor._reconnect_delay = recording_delay

        await asyncio.wait_for(monitor._connect_and_listen(), timeout=5.0)

        for d in sleep_durations[4:]:
            assert d == _MAX_BACKOFF

    async def test_backoff_resets_after_successful_connection(self, ws_server):
        """Successful WS connection resets backoff to initial value."""
        # Calls 1,2 fail (backoff 5, 10)
        # Call 3 succeeds, connects, processes fill, resets backoff to 5
        # Call 4 fails -- backoff should be 5, not 20
        ws_server.connection_handlers = [
            lambda ws: _send_fill_handler(ws, fill_id=1),
        ]

        config = _make_config(ws_server.url)
        client = FakeTradierClient(fail_on_calls={1, 2, 4})
        monitor = AccountMonitor(config, client, AsyncMock())
        monitor._running = True

        sleep_durations = []

        async def recording_delay(seconds):
            sleep_durations.append(seconds)
            if len(sleep_durations) >= 3:
                monitor._running = False

        monitor._reconnect_delay = recording_delay

        await asyncio.wait_for(monitor._connect_and_listen(), timeout=5.0)

        assert sleep_durations[0] == _INITIAL_BACKOFF       # 5  (fail 1)
        assert sleep_durations[1] == _INITIAL_BACKOFF * 2   # 10 (fail 2)
        assert sleep_durations[2] == _INITIAL_BACKOFF       # 5  (reset!)


# -- Stress tests ------------------------------------------------------------


class TestReconnectionStress:

    @pytest.mark.slow
    async def test_rapid_disconnect_cycles(self, ws_server):
        """Multiple rapid server disconnects don't crash or leak resources."""
        num_cycles = 10
        fills = []
        done = asyncio.Event()

        async def on_fill(event):
            fills.append(event)
            if len(fills) >= num_cycles:
                done.set()

        ws_server.connection_handlers = [
            lambda ws, fid=i: _send_fill_handler(ws, fill_id=fid)
            for i in range(num_cycles)
        ]

        config = _make_config(ws_server.url)
        client = FakeTradierClient()
        monitor = AccountMonitor(config, client, on_fill)
        monitor._running = True
        monitor._reconnect_delay = AsyncMock()

        await _run_until_done(monitor, done, timeout=15.0)

        assert len(fills) == num_cycles
        assert ws_server.connection_count == num_cycles
        assert client.session_calls == num_cycles

    async def test_stop_during_backoff_exits(self):
        """Setting _running=False during backoff breaks the reconnect loop."""
        config = _make_config("ws://localhost:1")
        client = FakeTradierClient(fail_on_calls={1, 2, 3})
        monitor = AccountMonitor(config, client, AsyncMock())
        monitor._running = True

        async def stop_on_second_delay(seconds):
            if client.session_calls >= 2:
                monitor._running = False

        monitor._reconnect_delay = stop_on_second_delay

        await asyncio.wait_for(monitor._connect_and_listen(), timeout=5.0)

        assert client.session_calls == 2


# -- Health check integration ------------------------------------------------


class TestHealthCheckReconnection:

    async def test_connected_state_set_on_ws_connect(self, ws_server):
        """HealthCheck receives websocket_connected=True when WS connects."""
        health = MagicMock()
        done = asyncio.Event()
        ws_server.connection_handlers = [
            lambda ws: _send_fill_handler(ws, fill_id=1),
        ]

        async def on_fill(event):
            done.set()

        config = _make_config(ws_server.url)
        client = FakeTradierClient()
        monitor = AccountMonitor(config, client, on_fill, health_check=health)
        monitor._running = True
        monitor._reconnect_delay = AsyncMock()

        await _run_until_done(monitor, done)

        connect_calls = [
            c for c in health.update.call_args_list
            if c.kwargs.get("websocket_connected") is True
        ]
        assert len(connect_calls) >= 1
        assert connect_calls[0].kwargs.get("status") == "running"

    async def test_disconnected_state_set_on_error(self):
        """HealthCheck receives websocket_connected=False on connection error."""
        health = MagicMock()
        config = _make_config("ws://localhost:1")
        client = FakeTradierClient(fail_on_calls={1})
        monitor = AccountMonitor(config, client, AsyncMock(), health_check=health)
        monitor._running = True

        async def stop_after_delay(seconds):
            monitor._running = False

        monitor._reconnect_delay = stop_after_delay

        await asyncio.wait_for(monitor._connect_and_listen(), timeout=5.0)

        disconnect_calls = [
            c for c in health.update.call_args_list
            if c.kwargs.get("websocket_connected") is False
        ]
        assert len(disconnect_calls) >= 1

    async def test_fill_updates_health_check(self, ws_server):
        """Fill event updates health check with timestamp and symbol."""
        health = MagicMock()
        done = asyncio.Event()
        ws_server.connection_handlers = [
            lambda ws: _send_fill_handler(ws, fill_id=1),
        ]

        async def on_fill(event):
            done.set()

        config = _make_config(ws_server.url)
        client = FakeTradierClient()
        monitor = AccountMonitor(config, client, on_fill, health_check=health)
        monitor._running = True
        monitor._reconnect_delay = AsyncMock()

        await _run_until_done(monitor, done)

        fill_calls = [
            c for c in health.update.call_args_list
            if "last_fill_symbol" in (c.kwargs or {})
        ]
        assert len(fill_calls) == 1
        assert fill_calls[0].kwargs["last_fill_symbol"] == "SPY"
        assert fill_calls[0].kwargs["last_fill_time"] is not None

    async def test_health_check_none_is_safe(self, ws_server):
        """Monitor operates normally when health_check is None."""
        fills = []
        done = asyncio.Event()
        ws_server.connection_handlers = [
            lambda ws: _send_fill_handler(ws, fill_id=1),
        ]

        async def on_fill(event):
            fills.append(event)
            done.set()

        config = _make_config(ws_server.url)
        client = FakeTradierClient()
        monitor = AccountMonitor(config, client, on_fill, health_check=None)
        monitor._running = True
        monitor._reconnect_delay = AsyncMock()

        await _run_until_done(monitor, done)

        assert len(fills) == 1
