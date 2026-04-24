"""
Central configuration for GUARDIAN.

Three-layer configuration with precedence:
  Environment variables > .env file > guardian_config.yaml > defaults

Uses pydantic-settings for automatic env var loading with TRADIER_ prefix.
"""

import logging
import os
from pathlib import Path

import yaml
from dotenv import load_dotenv
from pydantic import BaseModel, Field, field_validator
from pydantic_settings import BaseSettings

logger = logging.getLogger("guardian.config")

# Default config file location (relative to project root)
DEFAULT_CONFIG_PATH = Path(__file__).parent.parent / "config" / "guardian_config.yaml"


class TradierConfig(BaseSettings):
    """Tradier API configuration. Reads TRADIER_* env vars automatically."""

    api_token: str = ""
    account_id: str = ""
    sandbox: bool = True
    base_url: str = "https://api.tradier.com"
    ws_url: str = "wss://ws.tradier.com"

    model_config = {"env_prefix": "TRADIER_"}

    @property
    def effective_base_url(self) -> str:
        """Return sandbox or production base URL."""
        if self.sandbox:
            return "https://sandbox.tradier.com"
        return self.base_url

    @property
    def effective_ws_url(self) -> str:
        """Return sandbox or production WebSocket URL."""
        if self.sandbox:
            return "wss://sandbox-ws.tradier.com"
        return self.ws_url

    @property
    def is_configured(self) -> bool:
        """Check if API credentials are present."""
        return bool(self.api_token and self.account_id)


class ExitRules(BaseModel):
    """V1 exit rule parameters."""

    profit_target_pct: float = 0.20
    stop_loss_pct: float = 0.10
    order_duration: str = "day"
    max_hold_minutes: int | None = None
    eod_flatten: bool = False
    eod_flatten_time: str = "15:50"

    @field_validator("profit_target_pct")
    @classmethod
    def profit_target_positive(cls, v: float) -> float:
        if v <= 0:
            raise ValueError("profit_target_pct must be positive")
        return v

    @field_validator("stop_loss_pct")
    @classmethod
    def stop_loss_positive(cls, v: float) -> float:
        if v <= 0:
            raise ValueError("stop_loss_pct must be positive")
        return v

    @field_validator("eod_flatten_time")
    @classmethod
    def eod_flatten_time_valid(cls, v: str) -> str:
        parts = v.split(":")
        if len(parts) != 2:
            raise ValueError("eod_flatten_time must be HH:MM format")
        hh, mm = int(parts[0]), int(parts[1])
        if not (0 <= hh <= 23 and 0 <= mm <= 59):
            raise ValueError("hour must be 0-23, minute must be 0-59")
        if hh * 60 + mm >= 16 * 60:
            raise ValueError("eod_flatten_time must be before 16:00 (market close)")
        return v


class VixConfig(BaseModel):
    """VIX regime monitoring configuration."""

    enabled: bool = True
    poll_interval_seconds: int = 300
    low_max: float = 15.0
    normal_max: float = 18.0
    elevated_max: float = 22.0
    dangerous_max: float = 28.0


class PriceMonitorConfig(BaseModel):
    """Price monitoring configuration for MFE/MAE tracking."""

    enabled: bool = True
    backend: str = "rest"  # "rest" or "websocket"
    poll_interval_seconds: float = 5.0

    @field_validator("backend")
    @classmethod
    def backend_valid(cls, v: str) -> str:
        if v not in ("rest", "websocket"):
            raise ValueError("backend must be 'rest' or 'websocket'")
        return v

    @field_validator("poll_interval_seconds")
    @classmethod
    def poll_interval_positive(cls, v: float) -> float:
        if v <= 0:
            raise ValueError("poll_interval_seconds must be positive")
        return v


class AtlasBridgeConfig(BaseModel):
    """ATLAS signal bridge configuration for A/B exit comparison."""

    enabled: bool = False
    executions_path: str = ""
    poll_interval_seconds: float = 30.0
    mirrored_signals_path: Path = Path("./mirrored_signals.json")

    @field_validator("poll_interval_seconds")
    @classmethod
    def poll_interval_positive(cls, v: float) -> float:
        if v <= 0:
            raise ValueError("poll_interval_seconds must be positive")
        return v


class GuardianConfig(BaseModel):
    """Top-level GUARDIAN configuration."""

    tradier: TradierConfig = Field(default_factory=TradierConfig)
    exit_rules: ExitRules = Field(default_factory=ExitRules)
    vix: VixConfig = Field(default_factory=VixConfig)
    price_monitor: PriceMonitorConfig = Field(default_factory=PriceMonitorConfig)
    atlas_bridge: AtlasBridgeConfig = Field(default_factory=AtlasBridgeConfig)
    log_dir: Path = Path("./logs")
    state_file: Path = Path("./guardian_state.json")
    trade_journal_path: Path = Path("./trade_journal.jsonl")
    dry_run: bool = False


def load_config(
    yaml_path: Path | None = None,
    env_path: Path | None = None,
    sandbox: bool | None = None,
    dry_run: bool = False,
) -> GuardianConfig:
    """
    Load GUARDIAN configuration from YAML + environment variables.

    Args:
        yaml_path: Path to YAML config file. Defaults to config/guardian_config.yaml.
        env_path: Path to .env file. Defaults to project root .env.
        sandbox: Override sandbox mode. If None, uses env var / default (True).
        dry_run: Enable dry-run mode (log only, no real orders).

    Returns:
        Fully resolved GuardianConfig instance.
    """
    # Load .env file if it exists
    if env_path is None:
        env_path = Path(__file__).parent.parent / ".env"
    if env_path.exists():
        load_dotenv(env_path)
        logger.debug("Loaded .env from %s", env_path)

    # Load YAML defaults
    yaml_path = yaml_path or DEFAULT_CONFIG_PATH
    yaml_data: dict = {}
    if yaml_path.exists():
        with open(yaml_path) as f:
            yaml_data = yaml.safe_load(f) or {}
        logger.debug("Loaded YAML config from %s", yaml_path)

    # Build exit rules from YAML (env vars override via TradierConfig)
    exit_rules_data = yaml_data.get("exit_rules", {})
    exit_rules = ExitRules(**{k: v for k, v in exit_rules_data.items() if v is not None})

    # Build price monitor config from YAML
    pm_data = yaml_data.get("price_monitor", {})
    price_monitor = PriceMonitorConfig(**{k: v for k, v in pm_data.items() if v is not None})

    # Build atlas bridge config from YAML, with env var override for path
    ab_data = yaml_data.get("atlas_bridge", {})
    atlas_executions_env = os.environ.get("ATLAS_EXECUTIONS_PATH")
    if atlas_executions_env:
        ab_data["executions_path"] = atlas_executions_env
    atlas_bridge = AtlasBridgeConfig(**{k: v for k, v in ab_data.items() if v is not None})

    # Build persistence paths from YAML
    persistence = yaml_data.get("persistence", {})
    log_config = yaml_data.get("logging", {})

    # TradierConfig reads TRADIER_* env vars automatically via BaseSettings
    tradier = TradierConfig()
    if sandbox is not None:
        tradier = tradier.model_copy(update={"sandbox": sandbox})

    config = GuardianConfig(
        tradier=tradier,
        exit_rules=exit_rules,
        price_monitor=price_monitor,
        atlas_bridge=atlas_bridge,
        log_dir=Path(log_config.get("log_dir", "./logs")),
        state_file=Path(persistence.get("state_file", "./guardian_state.json")),
        trade_journal_path=Path(persistence.get("trade_journal", "./trade_journal.jsonl")),
        dry_run=dry_run,
    )

    logger.info(
        "Config loaded: sandbox=%s, dry_run=%s, profit_target=%s, stop_loss=%s",
        config.tradier.sandbox,
        config.dry_run,
        config.exit_rules.profit_target_pct,
        config.exit_rules.stop_loss_pct,
    )

    return config
