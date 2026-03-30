"""Tests for the HealthCheck module."""

import json
import time
from datetime import datetime, timezone
from unittest.mock import patch

import pytest

from guardian.health_check import HealthCheck


@pytest.fixture
def health_file(tmp_path):
    """Temporary health file path."""
    return tmp_path / "guardian_health.json"


@pytest.fixture
def health(health_file):
    """Fresh HealthCheck with temp health file."""
    return HealthCheck(health_file)


class TestInitialState:
    def test_status_is_starting(self, health):
        data = health.read()
        assert data["status"] == "starting"

    def test_started_at_is_set(self, health):
        data = health.read()
        assert data["started_at"] is not None
        # Should be a valid ISO timestamp
        datetime.fromisoformat(data["started_at"])

    def test_version_is_set(self, health):
        from guardian import __version__

        data = health.read()
        assert data["version"] == __version__

    def test_websocket_disconnected(self, health):
        data = health.read()
        assert data["websocket_connected"] is False

    def test_no_fill_data(self, health):
        data = health.read()
        assert data["last_fill_time"] is None
        assert data["last_fill_symbol"] is None

    def test_file_written_on_init(self, health_file):
        """Health file should exist immediately after construction."""
        health = HealthCheck(health_file)
        assert health_file.exists()
        data = json.loads(health_file.read_text())
        assert data["status"] == "starting"


class TestUpdate:
    def test_update_changes_status(self, health):
        health.update(status="running")
        data = health.read()
        assert data["status"] == "running"

    def test_update_multiple_fields(self, health):
        health.update(
            status="running",
            active_positions=3,
            websocket_connected=True,
        )
        data = health.read()
        assert data["status"] == "running"
        assert data["active_positions"] == 3
        assert data["websocket_connected"] is True

    def test_update_fill_info(self, health):
        fill_time = datetime.now(timezone.utc).isoformat()
        health.update(
            last_fill_time=fill_time,
            last_fill_symbol="SPY260220C00600000",
        )
        data = health.read()
        assert data["last_fill_time"] == fill_time
        assert data["last_fill_symbol"] == "SPY260220C00600000"

    def test_update_persists_to_disk(self, health, health_file):
        health.update(status="running", active_positions=5)
        raw = json.loads(health_file.read_text())
        assert raw["status"] == "running"
        assert raw["active_positions"] == 5


class TestHeartbeat:
    def test_heartbeat_updates_timestamp(self, health):
        before = health.read()["last_heartbeat"]
        time.sleep(0.01)
        health.heartbeat()
        after = health.read()["last_heartbeat"]
        assert after > before

    def test_heartbeat_does_not_change_status(self, health):
        health.update(status="running")
        health.heartbeat()
        data = health.read()
        assert data["status"] == "running"


class TestUptime:
    def test_uptime_increases(self, health):
        time.sleep(0.05)
        health.heartbeat()
        data = health.read()
        assert data["uptime_seconds"] >= 0.04

    def test_uptime_is_numeric(self, health):
        data = health.read()
        assert isinstance(data["uptime_seconds"], (int, float))
        assert data["uptime_seconds"] >= 0


class TestRead:
    def test_read_returns_file_contents(self, health):
        health.update(status="running", active_positions=2)
        data = health.read()
        assert data["status"] == "running"
        assert data["active_positions"] == 2

    def test_missing_file_returns_default(self, tmp_path):
        missing = tmp_path / "nonexistent_health.json"
        hc = HealthCheck.__new__(HealthCheck)
        hc.health_file = missing
        data = hc.read()
        assert data["status"] == "unknown"
        assert data["started_at"] is None
        assert data["version"] is None
        assert data["uptime_seconds"] == 0

    def test_corrupt_file_returns_default(self, health_file):
        health_file.write_text("NOT VALID JSON {{{")
        hc = HealthCheck.__new__(HealthCheck)
        hc.health_file = health_file
        data = hc.read()
        assert data["status"] == "unknown"
        assert data["started_at"] is None


class TestAtomicWrite:
    def test_no_tmp_file_left_behind(self, health, health_file):
        """After write, the .tmp file should not exist."""
        health.update(status="running")
        tmp_path = health_file.with_suffix(".tmp")
        assert not tmp_path.exists()
        assert health_file.exists()

    def test_file_is_valid_json_after_write(self, health, health_file):
        """File should always contain valid JSON."""
        health.update(status="running")
        data = json.loads(health_file.read_text())
        assert isinstance(data, dict)
        assert "status" in data
        assert "uptime_seconds" in data
