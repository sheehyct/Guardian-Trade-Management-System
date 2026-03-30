"""Tests for VixMonitor -- VIX regime classification and polling."""

import asyncio
import logging
from unittest.mock import AsyncMock, MagicMock

import pytest

from guardian.config import GuardianConfig, VixConfig
from guardian.vix_monitor import VixMonitor, VixRegime


# ------------------------------------------------------------------ fixtures


@pytest.fixture
def mock_client():
    """Mock TradierClient with async get_quote."""
    client = MagicMock()
    client.get_quote = AsyncMock(return_value={"symbol": "VIX", "last": 17.0})
    return client


@pytest.fixture
def vix_config():
    """Default VixConfig."""
    return VixConfig()


@pytest.fixture
def config(vix_config):
    """GuardianConfig with default VixConfig."""
    return GuardianConfig(vix=vix_config)


@pytest.fixture
def monitor(mock_client, config):
    """VixMonitor with mocked client and default config."""
    return VixMonitor(mock_client, config)


# ------------------------------------------------------------------ classification tests


class TestClassify:
    """Test VIX level classification into regimes."""

    def test_vix_below_low_max(self, monitor):
        """VIX=14.99 classifies as LOW."""
        assert monitor.classify(14.99) == VixRegime.LOW

    def test_vix_at_low_max_boundary(self, monitor):
        """VIX=15.0 (at low_max) classifies as NORMAL."""
        assert monitor.classify(15.0) == VixRegime.NORMAL

    def test_vix_below_normal_max(self, monitor):
        """VIX=17.99 classifies as NORMAL."""
        assert monitor.classify(17.99) == VixRegime.NORMAL

    def test_vix_at_normal_max_boundary(self, monitor):
        """VIX=18.0 (at normal_max) classifies as ELEVATED."""
        assert monitor.classify(18.0) == VixRegime.ELEVATED

    def test_vix_below_elevated_max(self, monitor):
        """VIX=21.99 classifies as ELEVATED."""
        assert monitor.classify(21.99) == VixRegime.ELEVATED

    def test_vix_at_elevated_max_boundary(self, monitor):
        """VIX=22.0 (at elevated_max) classifies as DANGEROUS."""
        assert monitor.classify(22.0) == VixRegime.DANGEROUS

    def test_vix_below_dangerous_max(self, monitor):
        """VIX=27.99 classifies as DANGEROUS."""
        assert monitor.classify(27.99) == VixRegime.DANGEROUS

    def test_vix_at_dangerous_max_boundary(self, monitor):
        """VIX=28.0 (at dangerous_max) classifies as CRISIS."""
        assert monitor.classify(28.0) == VixRegime.CRISIS

    def test_vix_zero(self, monitor):
        """VIX=0.0 edge case classifies as LOW."""
        assert monitor.classify(0.0) == VixRegime.LOW

    def test_vix_extreme_high(self, monitor):
        """VIX=100.0 edge case classifies as CRISIS."""
        assert monitor.classify(100.0) == VixRegime.CRISIS

    def test_custom_thresholds(self, mock_client):
        """Custom VixConfig thresholds are respected."""
        custom_config = GuardianConfig(
            vix=VixConfig(low_max=10.0, normal_max=20.0, elevated_max=30.0, dangerous_max=40.0)
        )
        mon = VixMonitor(mock_client, custom_config)
        assert mon.classify(9.99) == VixRegime.LOW
        assert mon.classify(10.0) == VixRegime.NORMAL
        assert mon.classify(19.99) == VixRegime.NORMAL
        assert mon.classify(20.0) == VixRegime.ELEVATED
        assert mon.classify(30.0) == VixRegime.DANGEROUS
        assert mon.classify(40.0) == VixRegime.CRISIS


# ------------------------------------------------------------------ polling tests


class TestPollOnce:
    """Test poll_once method."""

    @pytest.mark.asyncio
    async def test_poll_updates_vix_and_regime(self, monitor, mock_client):
        """poll_once updates current_vix and current_regime."""
        mock_client.get_quote.return_value = {"symbol": "VIX", "last": 20.5}
        regime = await monitor.poll_once()
        assert monitor.current_vix == 20.5
        assert monitor.current_regime == VixRegime.ELEVATED
        assert regime == VixRegime.ELEVATED

    @pytest.mark.asyncio
    async def test_poll_updates_timestamp(self, monitor, mock_client):
        """poll_once updates last_update timestamp."""
        assert monitor.last_update is None
        mock_client.get_quote.return_value = {"symbol": "VIX", "last": 16.0}
        await monitor.poll_once()
        assert monitor.last_update is not None

    @pytest.mark.asyncio
    async def test_failed_poll_retains_regime(self, monitor, mock_client):
        """Failed poll retains previous regime values."""
        mock_client.get_quote.return_value = {"symbol": "VIX", "last": 14.0}
        await monitor.poll_once()
        assert monitor.current_regime == VixRegime.LOW

        mock_client.get_quote.side_effect = Exception("network error")
        with pytest.raises(Exception, match="network error"):
            await monitor.poll_once()

        # Regime should still be LOW from the successful poll
        assert monitor.current_regime == VixRegime.LOW
        assert monitor.current_vix == 14.0

    @pytest.mark.asyncio
    async def test_regime_change_logged_info(self, monitor, mock_client, caplog):
        """Regime change is logged at INFO level."""
        # Default regime is NORMAL, polling with LOW vix triggers a change
        mock_client.get_quote.return_value = {"symbol": "VIX", "last": 10.0}
        with caplog.at_level(logging.INFO, logger="guardian.vix"):
            await monitor.poll_once()
        assert "VIX regime changed" in caplog.text
        assert "normal -> low" in caplog.text

    @pytest.mark.asyncio
    async def test_no_regime_change_logged_debug(self, monitor, mock_client, caplog):
        """No regime change logs at DEBUG level only."""
        # Set initial regime via poll
        mock_client.get_quote.return_value = {"symbol": "VIX", "last": 16.0}
        await monitor.poll_once()
        caplog.clear()

        # Same regime, should only log at DEBUG
        mock_client.get_quote.return_value = {"symbol": "VIX", "last": 17.0}
        with caplog.at_level(logging.DEBUG, logger="guardian.vix"):
            await monitor.poll_once()
        assert "VIX poll:" in caplog.text
        assert "VIX regime changed" not in caplog.text

    @pytest.mark.asyncio
    async def test_health_check_updated(self, monitor, mock_client):
        """Health check is updated on successful poll."""
        health = MagicMock()
        monitor._health_check = health
        mock_client.get_quote.return_value = {"symbol": "VIX", "last": 25.0}
        await monitor.poll_once()
        health.update.assert_called_once_with(vix_level=25.0, vix_regime="dangerous")

    @pytest.mark.asyncio
    async def test_health_check_failure_suppressed(self, monitor, mock_client):
        """Health check exception is silently suppressed."""
        health = MagicMock()
        health.update.side_effect = RuntimeError("health check broken")
        monitor._health_check = health
        mock_client.get_quote.return_value = {"symbol": "VIX", "last": 16.0}
        # Should not raise
        regime = await monitor.poll_once()
        assert regime == VixRegime.NORMAL

    @pytest.mark.asyncio
    async def test_poll_calls_get_quote_with_vix(self, monitor, mock_client):
        """poll_once calls get_quote with 'VIX' symbol."""
        await monitor.poll_once()
        mock_client.get_quote.assert_called_once_with("VIX")


# ------------------------------------------------------------------ snapshot tests


class TestSnapshot:
    """Test snapshot method."""

    def test_snapshot_before_poll(self, monitor):
        """snapshot() before any poll returns None values."""
        snap = monitor.snapshot()
        assert snap["vix_level"] is None
        assert snap["vix_regime"] == "normal"  # default regime
        assert snap["vix_last_update"] is None

    @pytest.mark.asyncio
    async def test_snapshot_after_poll(self, monitor, mock_client):
        """snapshot() after poll returns populated values."""
        mock_client.get_quote.return_value = {"symbol": "VIX", "last": 19.5}
        await monitor.poll_once()
        snap = monitor.snapshot()
        assert snap["vix_level"] == 19.5
        assert snap["vix_regime"] == "elevated"
        assert snap["vix_last_update"] is not None

    def test_snapshot_dict_structure(self, monitor):
        """snapshot() returns dict with expected keys."""
        snap = monitor.snapshot()
        assert set(snap.keys()) == {"vix_level", "vix_regime", "vix_last_update"}


# ------------------------------------------------------------------ lifecycle tests


class TestLifecycle:
    """Test start/stop lifecycle."""

    @pytest.mark.asyncio
    async def test_start_performs_initial_poll(self, monitor, mock_client):
        """start() performs an initial poll."""
        mock_client.get_quote.return_value = {"symbol": "VIX", "last": 16.5}
        await monitor.start()
        assert monitor.current_vix == 16.5
        assert monitor._running is True
        await monitor.stop()

    @pytest.mark.asyncio
    async def test_start_disabled_skips_polling(self, mock_client):
        """start() with disabled config skips all polling."""
        disabled_config = GuardianConfig(vix=VixConfig(enabled=False))
        mon = VixMonitor(mock_client, disabled_config)
        await mon.start()
        mock_client.get_quote.assert_not_called()
        assert mon._running is False
        assert mon._poll_task is None

    @pytest.mark.asyncio
    async def test_start_failed_initial_poll_still_starts(self, monitor, mock_client):
        """start() with failed initial poll still starts the background loop."""
        mock_client.get_quote.side_effect = Exception("API down")
        await monitor.start()
        # Should still be running despite initial poll failure
        assert monitor._running is True
        assert monitor._poll_task is not None
        # Default regime retained
        assert monitor.current_regime == VixRegime.NORMAL
        await monitor.stop()

    @pytest.mark.asyncio
    async def test_stop_cancels_task(self, monitor, mock_client):
        """stop() cancels the background task cleanly."""
        mock_client.get_quote.return_value = {"symbol": "VIX", "last": 16.0}
        await monitor.start()
        assert monitor._poll_task is not None
        await monitor.stop()
        assert monitor._running is False
        assert monitor._poll_task is None

    @pytest.mark.asyncio
    async def test_stop_idempotent(self, monitor, mock_client):
        """stop() can be called twice without error."""
        mock_client.get_quote.return_value = {"symbol": "VIX", "last": 16.0}
        await monitor.start()
        await monitor.stop()
        await monitor.stop()  # second call should not raise
        assert monitor._running is False
