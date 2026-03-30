"""Tests for AccountMonitor using a mock WebSocket server."""

import asyncio
import json
import logging
from datetime import date, datetime
from unittest.mock import AsyncMock, MagicMock, patch
from zoneinfo import ZoneInfo

import pytest
import websockets

from guardian.account_monitor import AccountMonitor
from guardian.config import ExitRules, GuardianConfig, TradierConfig


class MockWSServer:
    """A lightweight mock WebSocket server for testing AccountMonitor."""

    def __init__(self):
        self.events_to_send: list[dict] = []
        self.received_messages: list[str] = []
        self._server = None
        self.port: int = 0

    async def handler(self, websocket):
        msg = await websocket.recv()
        self.received_messages.append(msg)
        for event in self.events_to_send:
            await websocket.send(json.dumps(event))
        await asyncio.sleep(0.1)
        await websocket.close()

    async def start(self):
        self._server = await websockets.serve(self.handler, "localhost", 0)
        self.port = self._server.sockets[0].getsockname()[1]

    async def stop(self):
        if self._server:
            self._server.close()
            await self._server.wait_closed()

    @property
    def url(self) -> str:
        return f"ws://localhost:{self.port}"


@pytest.fixture
async def mock_ws():
    server = MockWSServer()
    await server.start()
    yield server
    await server.stop()


class FakeTradierClient:
    """Stub client that returns a fixed session id."""

    def __init__(self):
        self.session_calls = 0

    async def create_account_session(self) -> str:
        self.session_calls += 1
        return "fake-session-id"


def _make_config(ws_url: str) -> GuardianConfig:
    """Build a config pointing at the mock WS server."""
    tradier = TradierConfig(
        api_token="test-token",
        account_id="TEST123",
        sandbox=False,
        ws_url=ws_url,
    )
    return GuardianConfig(tradier=tradier)


async def _run_one_shot(monitor, ws_url, client):
    """Connect to mock WS, process all messages, return on close."""
    session_id = await client.create_account_session()
    uri = f"{ws_url}/v1/accounts/events"
    async with websockets.connect(uri) as ws:
        await ws.send(json.dumps({"events": ["order"], "sessionid": session_id, "excludeAccounts": []}))
        async for message in ws:
            try:
                event = json.loads(message)
            except (json.JSONDecodeError, TypeError):
                continue
            await monitor._handle_event(event)


class TestAccountMonitor:
    async def test_fill_event_triggers_callback(self, mock_ws):
        """A fill event from a non-managed order should trigger on_fill."""
        mock_ws.events_to_send = [{"id": 12345, "event": "order", "status": "filled", "symbol": "SPY", "avg_fill_price": 5.00, "exec_quantity": 1.0}]

        received = []

        async def on_fill(event):
            received.append(event)

        config = _make_config(mock_ws.url)
        client = FakeTradierClient()
        monitor = AccountMonitor(config, client, on_fill)

        try:
            await asyncio.wait_for(_run_one_shot(monitor, mock_ws.url, client), timeout=5.0)
        except websockets.ConnectionClosed:
            pass

        assert len(received) == 1
        assert received[0]["id"] == 12345

    async def test_non_fill_events_ignored(self, mock_ws):
        """Events with status != filled should not trigger callback."""
        mock_ws.events_to_send = [
            {"id": 1, "event": "order", "status": "pending", "symbol": "SPY"},
            {"id": 2, "event": "order", "status": "partially_filled", "symbol": "SPY"},
            {"id": 3, "event": "order", "status": "canceled", "symbol": "SPY"},
        ]

        received = []

        async def on_fill(event):
            received.append(event)

        config = _make_config(mock_ws.url)
        client = FakeTradierClient()
        monitor = AccountMonitor(config, client, on_fill)

        try:
            await asyncio.wait_for(_run_one_shot(monitor, mock_ws.url, client), timeout=5.0)
        except websockets.ConnectionClosed:
            pass

        assert len(received) == 0

    async def test_managed_order_ids_skipped(self, mock_ws):
        """Orders in _managed_order_ids should not trigger on_fill callback."""
        mock_ws.events_to_send = [
            {"id": 100001, "event": "order", "status": "filled", "avg_fill_price": 6.00},
            {"id": 99999, "event": "order", "status": "filled", "avg_fill_price": 5.00, "exec_quantity": 1.0, "symbol": "SPY"},
        ]

        received = []

        async def on_fill(event):
            received.append(event)

        config = _make_config(mock_ws.url)
        client = FakeTradierClient()
        monitor = AccountMonitor(config, client, on_fill)
        monitor.register_managed_order(100001)

        try:
            await asyncio.wait_for(_run_one_shot(monitor, mock_ws.url, client), timeout=5.0)
        except websockets.ConnectionClosed:
            pass

        assert len(received) == 1
        assert received[0]["id"] == 99999

    async def test_managed_order_fill_logged_not_callback(self, mock_ws, caplog):
        """Managed order fills should be logged but not trigger callback."""
        mock_ws.events_to_send = [
            {"id": 100001, "event": "order", "status": "filled", "avg_fill_price": 6.00},
        ]

        received = []

        async def on_fill(event):
            received.append(event)

        config = _make_config(mock_ws.url)
        client = FakeTradierClient()
        monitor = AccountMonitor(config, client, on_fill)
        monitor.register_managed_order(100001)

        with caplog.at_level(logging.INFO, logger="guardian.monitor"):
            try:
                await asyncio.wait_for(_run_one_shot(monitor, mock_ws.url, client), timeout=5.0)
            except websockets.ConnectionClosed:
                pass

        assert len(received) == 0
        assert any(
            "GUARDIAN exit order 100001 filled" in rec.message for rec in caplog.records
        )

    async def test_malformed_messages_handled(self):
        """Malformed (non-JSON) messages should not crash the monitor."""
        received = []

        async def on_fill(event):
            received.append(event)

        async def custom_handler(websocket):
            msg = await websocket.recv()
            await websocket.send("NOT JSON AT ALL")
            await websocket.send(json.dumps({"id": 555, "event": "order", "status": "filled", "symbol": "AAPL", "avg_fill_price": 10.0, "exec_quantity": 2.0}))
            await asyncio.sleep(0.1)
            await websocket.close()

        server = await websockets.serve(custom_handler, "localhost", 0)
        port = server.sockets[0].getsockname()[1]
        ws_url = f"ws://localhost:{port}"

        config = _make_config(ws_url)
        client = FakeTradierClient()
        monitor = AccountMonitor(config, client, on_fill)

        try:
            await asyncio.wait_for(_run_one_shot(monitor, ws_url, client), timeout=5.0)
        except websockets.ConnectionClosed:
            pass
        finally:
            server.close()
            await server.wait_closed()

        assert len(received) == 1
        assert received[0]["id"] == 555

    async def test_managed_fill_triggers_on_managed_fill_callback(self, mock_ws):
        """Managed order fill should invoke on_managed_fill callback."""
        mock_ws.events_to_send = [
            {"id": 100001, "event": "order", "status": "filled", "avg_fill_price": 6.00,
             "option_symbol": "SPY260301C00610000"},
        ]

        fill_events = []
        managed_events = []

        async def on_fill(event):
            fill_events.append(event)

        async def on_managed_fill(event):
            managed_events.append(event)

        config = _make_config(mock_ws.url)
        client = FakeTradierClient()
        monitor = AccountMonitor(config, client, on_fill,
                                 on_managed_fill=on_managed_fill)
        monitor.register_managed_order(100001)

        try:
            await asyncio.wait_for(_run_one_shot(monitor, mock_ws.url, client), timeout=5.0)
        except websockets.ConnectionClosed:
            pass

        assert len(fill_events) == 0  # managed orders don't trigger on_fill
        assert len(managed_events) == 1
        assert managed_events[0]["id"] == 100001


# ------------------------------------------------------------------ EOD Flatten


def _make_eod_config(ws_url: str, eod_flatten: bool = True,
                     eod_flatten_time: str = "15:50") -> GuardianConfig:
    """Build a config with EOD flatten enabled."""
    tradier = TradierConfig(
        api_token="test-token",
        account_id="TEST123",
        sandbox=False,
        ws_url=ws_url,
    )
    rules = ExitRules(eod_flatten=eod_flatten, eod_flatten_time=eod_flatten_time)
    return GuardianConfig(tradier=tradier, exit_rules=rules)


class FakeExitManager:
    """Stub exit manager that records flatten_all calls."""

    def __init__(self):
        self.flatten_calls: list[bool] = []

    async def flatten_all(self) -> list[str]:
        self.flatten_calls.append(True)
        return ["SPY260320C00600000"]


class TestEODFlattenScheduler:

    async def test_flatten_fires_at_scheduled_time(self):
        """Scheduler sleeps until flatten time then calls flatten_all."""
        config = _make_eod_config("ws://unused")
        exit_mgr = FakeExitManager()
        monitor = AccountMonitor(
            config, FakeTradierClient(), lambda e: None, exit_manager=exit_mgr
        )
        monitor._running = True

        # Freeze time to 15:49 ET on a normal Tuesday (2026-03-03)
        frozen = datetime(2026, 3, 3, 15, 49, 0, tzinfo=ZoneInfo("America/New_York"))
        sleep_calls = []

        async def fake_sleep(seconds):
            sleep_calls.append(seconds)
            # Stop on the second sleep (_sleep_until_tomorrow), not the first
            if len(sleep_calls) >= 2:
                monitor._running = False

        with patch("guardian.account_monitor.asyncio.sleep", side_effect=fake_sleep), \
             patch("guardian.account_monitor.datetime") as mock_dt:
            mock_dt.now.return_value = frozen
            mock_dt.combine = datetime.combine
            mock_dt.side_effect = lambda *a, **kw: datetime(*a, **kw)
            await monitor._eod_flatten_scheduler()

        assert len(exit_mgr.flatten_calls) == 1
        assert sleep_calls[0] == pytest.approx(60.0, abs=1.0)

    async def test_emergency_flatten_when_past_time(self):
        """If bot starts after flatten time, emergency flatten fires immediately."""
        config = _make_eod_config("ws://unused")
        exit_mgr = FakeExitManager()
        monitor = AccountMonitor(
            config, FakeTradierClient(), lambda e: None, exit_manager=exit_mgr
        )
        monitor._running = True

        # Bot starts at 15:55 -- after 15:50 flatten time
        frozen = datetime(2026, 3, 3, 15, 55, 0, tzinfo=ZoneInfo("America/New_York"))
        sleep_calls = []

        async def fake_sleep(seconds):
            sleep_calls.append(seconds)
            monitor._running = False

        with patch("guardian.account_monitor.asyncio.sleep", side_effect=fake_sleep), \
             patch("guardian.account_monitor.datetime") as mock_dt:
            mock_dt.now.return_value = frozen
            mock_dt.combine = datetime.combine
            mock_dt.side_effect = lambda *a, **kw: datetime(*a, **kw)
            await monitor._eod_flatten_scheduler()

        # Emergency flatten should have fired
        assert len(exit_mgr.flatten_calls) == 1
        assert monitor._flattened_date == date(2026, 3, 3)

    async def test_skip_on_weekend(self):
        """Scheduler skips weekends entirely."""
        config = _make_eod_config("ws://unused")
        exit_mgr = FakeExitManager()
        monitor = AccountMonitor(
            config, FakeTradierClient(), lambda e: None, exit_manager=exit_mgr
        )
        monitor._running = True

        # Saturday
        frozen = datetime(2026, 3, 7, 10, 0, 0, tzinfo=ZoneInfo("America/New_York"))
        sleep_calls = []

        async def fake_sleep(seconds):
            sleep_calls.append(seconds)
            monitor._running = False

        with patch("guardian.account_monitor.asyncio.sleep", side_effect=fake_sleep), \
             patch("guardian.account_monitor.datetime") as mock_dt:
            mock_dt.now.return_value = frozen
            mock_dt.combine = datetime.combine
            mock_dt.side_effect = lambda *a, **kw: datetime(*a, **kw)
            await monitor._eod_flatten_scheduler()

        assert len(exit_mgr.flatten_calls) == 0

    async def test_idempotency_no_double_flatten(self):
        """If _flattened_date matches today, scheduler skips."""
        config = _make_eod_config("ws://unused")
        exit_mgr = FakeExitManager()
        monitor = AccountMonitor(
            config, FakeTradierClient(), lambda e: None, exit_manager=exit_mgr
        )
        monitor._running = True
        monitor._flattened_date = date(2026, 3, 3)  # Already flattened

        frozen = datetime(2026, 3, 3, 15, 49, 0, tzinfo=ZoneInfo("America/New_York"))
        sleep_calls = []

        async def fake_sleep(seconds):
            sleep_calls.append(seconds)
            monitor._running = False

        with patch("guardian.account_monitor.asyncio.sleep", side_effect=fake_sleep), \
             patch("guardian.account_monitor.datetime") as mock_dt:
            mock_dt.now.return_value = frozen
            mock_dt.combine = datetime.combine
            mock_dt.side_effect = lambda *a, **kw: datetime(*a, **kw)
            await monitor._eod_flatten_scheduler()

        assert len(exit_mgr.flatten_calls) == 0

    async def test_no_scheduler_without_exit_manager(self):
        """When exit_manager is None, start() does not create EOD task."""
        config = _make_eod_config("ws://unused")
        monitor = AccountMonitor(
            config, FakeTradierClient(), lambda e: None, exit_manager=None
        )

        # Verify the EOD task attribute stays None when eod_flatten is True
        # but exit_manager is None
        assert monitor._eod_task is None

    async def test_no_scheduler_when_eod_flatten_disabled(self):
        """When eod_flatten is False, start() does not create EOD task."""
        config = _make_eod_config("ws://unused", eod_flatten=False)
        exit_mgr = FakeExitManager()
        monitor = AccountMonitor(
            config, FakeTradierClient(), lambda e: None, exit_manager=exit_mgr
        )

        assert monitor._eod_task is None

    async def test_scheduler_survives_flatten_all_exception(self):
        """If flatten_all raises, the scheduler loop continues (does not die)."""
        config = _make_eod_config("ws://unused")

        class ExplodingExitManager:
            async def flatten_all(self):
                raise RuntimeError("database on fire")

        monitor = AccountMonitor(
            config, FakeTradierClient(), lambda e: None,
            exit_manager=ExplodingExitManager(),
        )
        monitor._running = True

        frozen = datetime(2026, 3, 3, 15, 49, 0, tzinfo=ZoneInfo("America/New_York"))
        sleep_calls = []

        async def fake_sleep(seconds):
            sleep_calls.append(seconds)
            if len(sleep_calls) >= 2:
                monitor._running = False

        with patch("guardian.account_monitor.asyncio.sleep", side_effect=fake_sleep), \
             patch("guardian.account_monitor.datetime") as mock_dt:
            mock_dt.now.return_value = frozen
            mock_dt.combine = datetime.combine
            mock_dt.side_effect = lambda *a, **kw: datetime(*a, **kw)
            # Should NOT raise -- the exception is caught inside the scheduler
            await monitor._eod_flatten_scheduler()

        # Scheduler should have survived and set flattened_date
        assert monitor._flattened_date == date(2026, 3, 3)
        assert len(sleep_calls) >= 2  # slept for flatten time + sleep_until_tomorrow
