"""Tests for the periodic heartbeat loop in run_guardian.py."""

import asyncio
from unittest.mock import MagicMock

import pytest

from scripts.run_guardian import _heartbeat_loop


@pytest.fixture
def mock_health():
    """Mock HealthCheck with a heartbeat() method."""
    h = MagicMock()
    h.heartbeat = MagicMock()
    return h


class TestHeartbeatLoop:
    @pytest.mark.asyncio
    async def test_heartbeat_called_within_interval(self, mock_health):
        """Heartbeat fires within 2x the configured interval."""
        shutdown = asyncio.Event()
        interval = 0.05  # 50ms for fast testing

        task = asyncio.create_task(
            _heartbeat_loop(mock_health, shutdown, interval=interval)
        )
        # Wait enough for at least one heartbeat
        await asyncio.sleep(interval * 2.5)
        shutdown.set()
        await task

        assert mock_health.heartbeat.call_count >= 1

    @pytest.mark.asyncio
    async def test_exits_promptly_on_shutdown(self, mock_health):
        """Loop exits quickly when shutdown_event is set."""
        shutdown = asyncio.Event()
        interval = 10  # Long interval — should NOT wait this long

        task = asyncio.create_task(
            _heartbeat_loop(mock_health, shutdown, interval=interval)
        )
        await asyncio.sleep(0.01)
        shutdown.set()
        # Should exit well before the 10s interval
        await asyncio.wait_for(task, timeout=1.0)

    @pytest.mark.asyncio
    async def test_oserror_is_nonfatal(self, mock_health):
        """OSError during heartbeat does not kill the loop."""
        shutdown = asyncio.Event()
        interval = 0.05
        call_count = 0

        def flaky_heartbeat():
            nonlocal call_count
            call_count += 1
            if call_count == 1:
                raise OSError("disk full")
            # Subsequent calls succeed

        mock_health.heartbeat = flaky_heartbeat

        task = asyncio.create_task(
            _heartbeat_loop(mock_health, shutdown, interval=interval)
        )
        # Wait for multiple cycles
        await asyncio.sleep(interval * 5)
        shutdown.set()
        await task

        # Loop survived the OSError and called heartbeat more than once
        assert call_count >= 2
