"""Tests for GUARDIAN configuration system."""

import os
from pathlib import Path

import pytest
import yaml

from guardian.config import (
    DEFAULT_CONFIG_PATH,
    ExitRules,
    GuardianConfig,
    PriceMonitorConfig,
    TradierConfig,
    load_config,
)


class TestTradierConfig:
    """Test Tradier API configuration."""

    def test_default_sandbox_mode(self):
        config = TradierConfig()
        assert config.sandbox is True

    def test_sandbox_urls(self):
        config = TradierConfig(sandbox=True)
        assert config.effective_base_url == "https://sandbox.tradier.com"
        assert config.effective_ws_url == "wss://sandbox-ws.tradier.com"

    def test_production_urls(self):
        config = TradierConfig(sandbox=False)
        assert config.effective_base_url == "https://api.tradier.com"
        assert config.effective_ws_url == "wss://ws.tradier.com"

    def test_is_configured_with_credentials(self):
        config = TradierConfig(api_token="tok", account_id="acc")
        assert config.is_configured is True

    def test_is_not_configured_without_credentials(self):
        config = TradierConfig()
        assert config.is_configured is False

    def test_env_var_loading(self, monkeypatch):
        monkeypatch.setenv("TRADIER_API_TOKEN", "env-token")
        monkeypatch.setenv("TRADIER_ACCOUNT_ID", "env-account")
        config = TradierConfig()
        assert config.api_token == "env-token"
        assert config.account_id == "env-account"


class TestExitRules:
    """Test exit rule configuration."""

    def test_default_values(self):
        rules = ExitRules()
        assert rules.profit_target_pct == 0.20
        assert rules.stop_loss_pct == 0.10
        assert rules.order_duration == "day"
        assert rules.max_hold_minutes is None
        assert rules.eod_flatten is False
        assert rules.eod_flatten_time == "15:50"

    def test_custom_values(self):
        rules = ExitRules(profit_target_pct=0.30, stop_loss_pct=0.15)
        assert rules.profit_target_pct == 0.30
        assert rules.stop_loss_pct == 0.15

    def test_negative_profit_target_rejected(self):
        with pytest.raises(ValueError, match="profit_target_pct must be positive"):
            ExitRules(profit_target_pct=-0.10)

    def test_negative_stop_loss_rejected(self):
        with pytest.raises(ValueError, match="stop_loss_pct must be positive"):
            ExitRules(stop_loss_pct=-0.05)

    def test_zero_profit_target_rejected(self):
        with pytest.raises(ValueError):
            ExitRules(profit_target_pct=0.0)

    def test_eod_flatten_time_valid(self):
        rules = ExitRules(eod_flatten_time="15:30")
        assert rules.eod_flatten_time == "15:30"

    def test_eod_flatten_time_missing_colon_rejected(self):
        with pytest.raises(ValueError, match="HH:MM"):
            ExitRules(eod_flatten_time="1550")

    def test_eod_flatten_time_after_close_rejected(self):
        with pytest.raises(ValueError, match="before 16:00"):
            ExitRules(eod_flatten_time="16:30")

    def test_eod_flatten_time_at_close_rejected(self):
        with pytest.raises(ValueError, match="before 16:00"):
            ExitRules(eod_flatten_time="16:00")


class TestGuardianConfig:
    """Test top-level configuration."""

    def test_defaults(self):
        config = GuardianConfig()
        assert config.dry_run is False
        assert config.tradier.sandbox is True
        assert config.exit_rules.profit_target_pct == 0.20

    def test_dry_run_mode(self):
        config = GuardianConfig(dry_run=True)
        assert config.dry_run is True


class TestLoadConfig:
    """Test config loading from YAML and environment."""

    def test_load_from_yaml(self, tmp_path):
        yaml_content = {
            "exit_rules": {
                "profit_target_pct": 0.25,
                "stop_loss_pct": 0.12,
                "eod_flatten": False,
            }
        }
        yaml_path = tmp_path / "test_config.yaml"
        with open(yaml_path, "w") as f:
            yaml.dump(yaml_content, f)

        config = load_config(yaml_path=yaml_path)
        assert config.exit_rules.profit_target_pct == 0.25
        assert config.exit_rules.stop_loss_pct == 0.12
        assert config.exit_rules.eod_flatten is False

    def test_load_with_sandbox_override(self, tmp_path):
        yaml_path = tmp_path / "empty.yaml"
        yaml_path.write_text("{}")
        config = load_config(yaml_path=yaml_path, sandbox=False)
        assert config.tradier.sandbox is False

    def test_load_with_dry_run(self, tmp_path):
        yaml_path = tmp_path / "empty.yaml"
        yaml_path.write_text("{}")
        config = load_config(yaml_path=yaml_path, dry_run=True)
        assert config.dry_run is True

    def test_load_missing_yaml_uses_defaults(self, tmp_path):
        config = load_config(yaml_path=tmp_path / "nonexistent.yaml")
        assert config.exit_rules.profit_target_pct == 0.20
        assert config.exit_rules.stop_loss_pct == 0.10

    def test_load_persistence_paths_from_yaml(self, tmp_path):
        yaml_content = {
            "persistence": {
                "state_file": "/custom/state.json",
                "trade_journal": "/custom/journal.json",
            }
        }
        yaml_path = tmp_path / "config.yaml"
        with open(yaml_path, "w") as f:
            yaml.dump(yaml_content, f)

        config = load_config(yaml_path=yaml_path)
        assert config.state_file == Path("/custom/state.json")
        assert config.trade_journal_path == Path("/custom/journal.json")

    def test_default_config_path_exists(self):
        assert DEFAULT_CONFIG_PATH.exists(), (
            f"Default config file should exist at {DEFAULT_CONFIG_PATH}"
        )

    def test_load_price_monitor_from_yaml(self, tmp_path):
        yaml_content = {
            "price_monitor": {
                "enabled": True,
                "backend": "websocket",
                "poll_interval_seconds": 3.0,
            }
        }
        yaml_path = tmp_path / "config.yaml"
        with open(yaml_path, "w") as f:
            yaml.dump(yaml_content, f)

        config = load_config(yaml_path=yaml_path)
        assert config.price_monitor.enabled is True
        assert config.price_monitor.backend == "websocket"
        assert config.price_monitor.poll_interval_seconds == 3.0

    def test_missing_price_monitor_section_uses_defaults(self, tmp_path):
        yaml_path = tmp_path / "empty.yaml"
        yaml_path.write_text("{}")
        config = load_config(yaml_path=yaml_path)
        assert config.price_monitor.enabled is True
        assert config.price_monitor.backend == "rest"
        assert config.price_monitor.poll_interval_seconds == 5.0


class TestPriceMonitorConfig:
    """Test PriceMonitorConfig validation."""

    def test_defaults(self):
        config = PriceMonitorConfig()
        assert config.enabled is True
        assert config.backend == "rest"
        assert config.poll_interval_seconds == 5.0

    def test_invalid_backend_rejected(self):
        with pytest.raises(ValueError, match="backend must be"):
            PriceMonitorConfig(backend="grpc")

    def test_negative_poll_interval_rejected(self):
        with pytest.raises(ValueError, match="poll_interval_seconds must be positive"):
            PriceMonitorConfig(poll_interval_seconds=-1.0)
