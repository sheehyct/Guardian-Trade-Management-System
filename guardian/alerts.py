"""
Notification / alerting system for GUARDIAN.

V1: Console-only alerts via Python logging.
Future providers: SMS (Twilio), push notifications, email.
"""

import logging
from typing import Protocol, runtime_checkable


@runtime_checkable
class AlertProvider(Protocol):
    def send_alert(self, title: str, message: str, level: str = "info") -> None: ...


class ConsoleAlertProvider:
    """V1: Log alerts to console/log file."""

    def __init__(self):
        self.logger = logging.getLogger("guardian.alerts")

    def send_alert(self, title: str, message: str, level: str = "info") -> None:
        log_fn = getattr(self.logger, level, self.logger.info)
        log_fn("[ALERT] %s: %s", title, message)
