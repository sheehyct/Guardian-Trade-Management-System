"""
Configuration for the Coinbase FCM Futures ratchet exit manager.

Three-layer configuration with precedence:
  Environment variables (COINBASE_ prefix) > .env file > YAML > defaults

Instrument-specific ratchet parameters loaded from coinbase_instruments.yaml.
"""

import logging
from pathlib import Path

import yaml
from dotenv import load_dotenv
from pydantic import BaseModel, Field, field_validator
from pydantic_settings import BaseSettings

logger = logging.getLogger("guardian.coinbase.config")

DEFAULT_CONFIG_PATH = Path(__file__).parent.parent.parent / "config" / "coinbase_config.yaml"
DEFAULT_INSTRUMENTS_PATH = Path(__file__).parent.parent.parent / "config" / "coinbase_instruments.yaml"


class CoinbaseApiConfig(BaseSettings):
    """Coinbase CDP API credentials. Reads COINBASE_* env vars automatically."""

    api_key_name: str = ""
    api_key_secret: str = ""

    model_config = {"env_prefix": "COINBASE_"}

    @property
    def is_configured(self) -> bool:
        return bool(self.api_key_name and self.api_key_secret)


class RatchetParams(BaseModel):
    """Per-instrument ratchet parameters."""

    ratchet_step: float  # ticks of favorable move to trigger SL adjustment
    sl_trail_ratio: float  # fraction of favorable move to protect (0.0-1.0)
    breakeven_threshold: float  # ticks to move SL to breakeven
    breakeven_buffer: float  # ticks above/below entry for breakeven SL
    extend_tp: bool = False
    tp_extension_ratio: float = 0.0
    max_ratchets: int = 20
    sl_slippage_ticks: float = 100  # limit offset for broker safety net stop

    @field_validator("sl_trail_ratio")
    @classmethod
    def trail_ratio_range(cls, v: float) -> float:
        if not 0.0 < v <= 1.0:
            raise ValueError("sl_trail_ratio must be in (0.0, 1.0]")
        return v

    @field_validator("ratchet_step")
    @classmethod
    def ratchet_step_positive(cls, v: float) -> float:
        if v <= 0:
            raise ValueError("ratchet_step must be positive")
        return v

    @field_validator("breakeven_threshold")
    @classmethod
    def breakeven_threshold_positive(cls, v: float) -> float:
        if v <= 0:
            raise ValueError("breakeven_threshold must be positive")
        return v

    @field_validator("breakeven_buffer")
    @classmethod
    def breakeven_buffer_non_negative(cls, v: float) -> float:
        if v < 0:
            raise ValueError("breakeven_buffer must be non-negative")
        return v

    @field_validator("max_ratchets")
    @classmethod
    def max_ratchets_positive(cls, v: int) -> int:
        if v <= 0:
            raise ValueError("max_ratchets must be positive")
        return v

    @field_validator("tp_extension_ratio")
    @classmethod
    def tp_extension_ratio_range(cls, v: float) -> float:
        if v < 0:
            raise ValueError("tp_extension_ratio must be non-negative")
        return v


class InstrumentConfig(BaseModel):
    """Configuration for a single futures instrument."""

    display_name: str
    tick_size: float
    tick_value: float  # dollar value per tick per contract
    default_tp_ticks: float  # default take-profit distance in ticks
    default_sl_ticks: float  # default stop-loss distance in ticks
    ratchet: RatchetParams
    session_hours: str | None = None  # e.g. "SUN-FRI 18:00-17:00 ET", null for 24/7

    @field_validator("tick_size")
    @classmethod
    def tick_size_positive(cls, v: float) -> float:
        if v <= 0:
            raise ValueError("tick_size must be positive")
        return v

    @field_validator("tick_value")
    @classmethod
    def tick_value_positive(cls, v: float) -> float:
        if v <= 0:
            raise ValueError("tick_value must be positive")
        return v


class CoinbaseGuardianConfig(BaseModel):
    """Top-level Coinbase GUARDIAN configuration."""

    api: CoinbaseApiConfig = Field(default_factory=CoinbaseApiConfig)
    dry_run: bool = False

    # Polling intervals
    position_poll_interval: float = 30.0
    price_poll_interval: float = 1.0
    order_check_interval: float = 10.0

    # Persistence paths
    state_file: Path = Path("./coinbase_state.json")
    trade_journal_path: Path = Path("./coinbase_journal.json")
    log_dir: Path = Path("./logs")

    # Health
    health_file: Path = Path("./coinbase_health.json")

    # Instruments (populated from coinbase_instruments.yaml)
    instruments: dict[str, InstrumentConfig] = Field(default_factory=dict)

    @field_validator("position_poll_interval", "price_poll_interval", "order_check_interval")
    @classmethod
    def interval_positive(cls, v: float) -> float:
        if v <= 0:
            raise ValueError("interval must be positive")
        return v


def _load_instruments(path: Path) -> dict[str, InstrumentConfig]:
    """Load instrument configs from YAML file."""
    if not path.exists():
        logger.warning("Instruments file not found: %s", path)
        return {}

    with open(path) as f:
        data = yaml.safe_load(f) or {}

    instruments_data = data.get("instruments", {})
    result = {}
    for key, values in instruments_data.items():
        try:
            result[key] = InstrumentConfig(**values)
        except Exception:
            logger.exception("Failed to load instrument config for %s", key)

    logger.info("Loaded %d instrument configs", len(result))
    return result


def load_coinbase_config(
    yaml_path: Path | None = None,
    env_path: Path | None = None,
    instruments_path: Path | None = None,
    dry_run: bool = False,
) -> CoinbaseGuardianConfig:
    """
    Load Coinbase GUARDIAN configuration from YAML + environment variables.

    Args:
        yaml_path: Path to main YAML config. Defaults to config/coinbase_config.yaml.
        env_path: Path to .env file. Defaults to project root .env.
        instruments_path: Path to instruments YAML. Defaults to config/coinbase_instruments.yaml.
        dry_run: Enable dry-run mode (log only, no real orders).

    Returns:
        Fully resolved CoinbaseGuardianConfig instance.
    """
    if env_path is None:
        env_path = Path(__file__).parent.parent.parent / ".env"
    if env_path.exists():
        load_dotenv(env_path)
        logger.debug("Loaded .env from %s", env_path)

    yaml_path = yaml_path or DEFAULT_CONFIG_PATH
    yaml_data: dict = {}
    if yaml_path.exists():
        with open(yaml_path) as f:
            yaml_data = yaml.safe_load(f) or {}
        logger.debug("Loaded YAML config from %s", yaml_path)

    # CoinbaseApiConfig reads COINBASE_* env vars automatically
    api = CoinbaseApiConfig()

    # Persistence paths from YAML
    persistence = yaml_data.get("persistence", {})
    log_config = yaml_data.get("logging", {})
    monitoring = yaml_data.get("monitoring", {})

    # Load instruments
    instruments_path = instruments_path or DEFAULT_INSTRUMENTS_PATH
    instruments = _load_instruments(instruments_path)

    config = CoinbaseGuardianConfig(
        api=api,
        dry_run=dry_run,
        position_poll_interval=monitoring.get("position_poll_interval", 30.0),
        price_poll_interval=monitoring.get("price_poll_interval", 1.0),
        order_check_interval=monitoring.get("order_check_interval", 10.0),
        state_file=Path(persistence.get("state_file", "./coinbase_state.json")),
        trade_journal_path=Path(persistence.get("trade_journal", "./coinbase_journal.json")),
        log_dir=Path(log_config.get("log_dir", "./logs")),
        health_file=Path(persistence.get("health_file", "./coinbase_health.json")),
        instruments=instruments,
    )

    logger.info(
        "Coinbase config loaded: dry_run=%s, instruments=%d, configured=%s",
        config.dry_run,
        len(config.instruments),
        config.api.is_configured,
    )

    return config
