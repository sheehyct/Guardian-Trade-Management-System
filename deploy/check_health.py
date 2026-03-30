#!/usr/bin/env python3
"""
GUARDIAN health checker — standalone, stdlib-only.

Reads guardian_health.json and exits 0 (healthy) or 1 (unhealthy).
Designed for cron watchdog or external monitoring.

Usage:
    python3 /opt/guardian/deploy/check_health.py
    echo $?   # 0 = healthy, 1 = unhealthy
"""

import json
import sys
from datetime import datetime, timezone
from pathlib import Path

HEALTH_FILE = Path("/opt/guardian/guardian_health.json")
MAX_HEARTBEAT_AGE_SECONDS = 120
HEALTHY_STATUSES = {"running", "starting"}


def check_health(health_file: Path = HEALTH_FILE) -> tuple[bool, str]:
    """Check GUARDIAN health. Returns (is_healthy, reason)."""
    if not health_file.exists():
        return False, f"Health file not found: {health_file}"

    try:
        with open(health_file) as f:
            data = json.load(f)
    except (json.JSONDecodeError, OSError) as e:
        return False, f"Cannot read health file: {e}"

    status = data.get("status")
    if status not in HEALTHY_STATUSES:
        return False, f"Unhealthy status: {status}"

    heartbeat = data.get("last_heartbeat")
    if not heartbeat:
        return False, "No heartbeat recorded"

    try:
        heartbeat_time = datetime.fromisoformat(heartbeat)
    except (ValueError, TypeError) as e:
        return False, f"Invalid heartbeat timestamp: {e}"

    age = (datetime.now(timezone.utc) - heartbeat_time).total_seconds()
    if age > MAX_HEARTBEAT_AGE_SECONDS:
        return False, f"Heartbeat stale: {age:.0f}s old (max {MAX_HEARTBEAT_AGE_SECONDS}s)"

    return True, f"Healthy (status={status}, heartbeat={age:.0f}s ago)"


def main():
    healthy, reason = check_health()
    print(reason)
    sys.exit(0 if healthy else 1)


if __name__ == "__main__":
    main()
