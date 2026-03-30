"""Tests for the alerts module."""

import logging

from guardian.alerts import AlertProvider, ConsoleAlertProvider


class TestConsoleAlertProvider:
    def test_implements_protocol(self):
        """ConsoleAlertProvider satisfies the AlertProvider protocol."""
        provider = ConsoleAlertProvider()
        assert isinstance(provider, AlertProvider)

    def test_send_info_alert(self, caplog):
        """Info alert logs at INFO level."""
        provider = ConsoleAlertProvider()
        with caplog.at_level(logging.INFO, logger="guardian.alerts"):
            provider.send_alert("Test Title", "Test message body")

        assert "Test Title" in caplog.text
        assert "Test message body" in caplog.text

    def test_send_warning_alert(self, caplog):
        """Warning alert logs at WARNING level."""
        provider = ConsoleAlertProvider()
        with caplog.at_level(logging.WARNING, logger="guardian.alerts"):
            provider.send_alert("Warn", "Something happened", level="warning")

        assert "Warn" in caplog.text

    def test_send_error_alert(self, caplog):
        """Error alert logs at ERROR level."""
        provider = ConsoleAlertProvider()
        with caplog.at_level(logging.ERROR, logger="guardian.alerts"):
            provider.send_alert("Error", "Bad thing", level="error")

        assert "Bad thing" in caplog.text

    def test_invalid_level_falls_back_to_info(self, caplog):
        """Unknown level falls back to logger.info."""
        provider = ConsoleAlertProvider()
        with caplog.at_level(logging.INFO, logger="guardian.alerts"):
            provider.send_alert("Fallback", "Should use info", level="nonexistent")

        assert "Fallback" in caplog.text
