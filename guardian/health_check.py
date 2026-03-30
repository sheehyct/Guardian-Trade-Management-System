"""
Lightweight health check for GUARDIAN.

Writes a JSON status file that external monitoring (cron, VPS watchdog)
can read to determine system health. No HTTP server needed.

Key responsibilities:
- Track system vitals (uptime, status, websocket state, fill activity)
- Persist health status atomically (write-to-tmp + os.replace)
- Provide safe reads that tolerate missing or corrupt files
"""

import json
import logging
import os
from datetime import datetime, timezone
from pathlib import Path

from guardian import __version__

logger = logging.getLogger("guardian.health")


class HealthCheck:
    """Tracks and persists GUARDIAN system vitals."""

    def __init__(self, health_file: Path):
        self.health_file = health_file
        self._started_at = datetime.now(timezone.utc)
        self._vitals: dict = {
            "status": "starting",
            "started_at": self._started_at.isoformat(),
            "last_heartbeat": self._started_at.isoformat(),
            "active_positions": 0,
            "websocket_connected": False,
            "last_fill_time": None,
            "last_fill_symbol": None,
            "version": __version__,
        }
        self._write()

    def update(self, **kwargs):
        """Merge kwargs into vitals and write to disk."""
        self._vitals.update(kwargs)
        self._write()

    def heartbeat(self):
        """Update last_heartbeat timestamp and write to disk."""
        self._vitals["last_heartbeat"] = datetime.now(timezone.utc).isoformat()
        self._write()

    def read(self) -> dict:
        """Read current health from file. Returns safe default if missing or corrupt."""
        if not self.health_file.exists():
            return self._default_status()

        try:
            with open(self.health_file) as f:
                return json.load(f)
        except (json.JSONDecodeError, OSError) as e:
            logger.warning("Corrupt health file %s: %s", self.health_file, e)
            return self._default_status()

    def _write(self):
        """Persist vitals atomically: write to .tmp then os.replace."""
        data = dict(self._vitals)
        data["uptime_seconds"] = self._calculate_uptime()

        tmp_path = self.health_file.with_suffix(".tmp")
        with open(tmp_path, "w") as f:
            json.dump(data, f, indent=2)
        os.replace(tmp_path, self.health_file)

    def _calculate_uptime(self) -> float:
        """Return seconds since started_at."""
        delta = datetime.now(timezone.utc) - self._started_at
        return round(delta.total_seconds(), 2)

    @staticmethod
    def _default_status() -> dict:
        """Safe default when no health file is available."""
        return {
            "status": "unknown",
            "started_at": None,
            "last_heartbeat": None,
            "active_positions": 0,
            "websocket_connected": False,
            "last_fill_time": None,
            "last_fill_symbol": None,
            "version": None,
            "uptime_seconds": 0,
        }
