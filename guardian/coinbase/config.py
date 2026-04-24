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
from pydantic import BaseModel, Field, field_validator, model_validator
from pydantic_settings import BaseSettings


logger = logging.getLogger("guardian.coinbase.config")

DEFAULT_CONFIG_PATH = Path(__file__).parent.parent.parent / "config" / "coinbase_config.yaml"
DEFAULT_INSTRUMENTS_PATH = (
    Path(__file__).parent.parent.parent / "config" / "coinbase_instruments.yaml"
)


class CoinbaseApiConfig(BaseSettings):
    """Coinbase CDP API credentials. Reads COINBASE_* env vars automatically."""

    api_key_name: str = ""
    api_key_secret: str = ""

    model_config = {"env_prefix": "COINBASE_"}

    @property
    def is_configured(self) -> bool:
        return bool(self.api_key_name and self.api_key_secret)


class TPLadderRung(BaseModel):
    """Per-instrument TP ladder rung: offset from entry + qty fraction.

    Consumed by :class:`guardian.coinbase.tp_ladder.TPLadder` (Phase 2
    scale-out ladder). Kept in ``config.py`` alongside :class:`RatchetParams`
    so YAML-loaded instrument configs can round-trip through Pydantic
    without touching the tp_ladder module.
    """

    ticks: float
    qty_pct: float

    @field_validator("ticks")
    @classmethod
    def ticks_positive(cls, v: float) -> float:
        if v <= 0:
            raise ValueError("ticks must be positive (offset from entry)")
        return v

    @field_validator("qty_pct")
    @classmethod
    def qty_pct_range(cls, v: float) -> float:
        if not 0.0 < v <= 1.0:
            raise ValueError("qty_pct must be in (0.0, 1.0]")
        return v


class RatchetParams(BaseModel):
    """Per-instrument ratchet parameters."""

    ratchet_step: float  # ticks of favorable move to trigger SL adjustment
    sl_trail_ratio: float  # fraction of favorable move to protect (0.0-1.0)
    breakeven_threshold: float  # ticks to move SL to breakeven
    breakeven_buffer: float  # ticks above/below entry for breakeven SL
    max_ratchets: int = 20
    sl_slippage_ticks: float = 100  # limit offset between disaster stop trigger and its limit price
    # Phase 3 (GUARDIAN-32): how far the broker disaster stop sits from entry,
    # expressed as a multiplier of default_sl_ticks. Placed once at adoption
    # and never trailed. The soft stop (sl_price, client-side market-order
    # exit) is the primary exit; the disaster stop only fires if GUARDIAN
    # crashes or network fails. Default 1.5x keeps the disaster stop outside
    # normal stop-hunt territory while still bounding worst-case slippage.
    # Must be >= 1.0 (disaster stop never tighter than the soft stop).
    disaster_stop_multiplier: float = 1.5
    # Phase 2 (GUARDIAN-27): optional scale-out ladder. When present,
    # the ladder owns the take-profit; if absent, a single TP is placed
    # at entry +/- default_tp_ticks * tick_size. Rungs fill opportunistically;
    # sum of qty_pct values must equal 1.0.
    tp_ladder: list[TPLadderRung] | None = None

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

    @field_validator("disaster_stop_multiplier")
    @classmethod
    def disaster_stop_multiplier_ge_one(cls, v: float) -> float:
        if v < 1.0:
            raise ValueError(
                "disaster_stop_multiplier must be >= 1.0 -- a multiplier < 1 would "
                "place the broker disaster stop INSIDE the soft stop distance, "
                "letting it fire first on normal noise (defeats the safety-net role)"
            )
        return v

    @field_validator("tp_ladder")
    @classmethod
    def tp_ladder_pct_sum(cls, v: list[TPLadderRung] | None) -> list[TPLadderRung] | None:
        if v is None:
            return v
        if not v:
            raise ValueError("tp_ladder must contain at least one rung when set")
        pct_sum = sum(r.qty_pct for r in v)
        if abs(pct_sum - 1.0) > 1e-6:
            raise ValueError(f"tp_ladder qty_pct values must sum to 1.0 (got {pct_sum:.6f})")
        return v

    @model_validator(mode="after")
    def buffer_less_than_threshold(self) -> "RatchetParams":
        if self.breakeven_buffer >= self.breakeven_threshold:
            raise ValueError(
                f"breakeven_buffer ({self.breakeven_buffer}) must be < "
                f"breakeven_threshold ({self.breakeven_threshold}) -- "
                f"otherwise the breakeven stop will be placed beyond "
                f"current market price and rejected by the exchange"
            )
        return self


class RegimeConfig(BaseModel):
    """Per-instrument overrides for the market-regime tagger (Phase 1.6).

    The module-default thresholds (low < 0.5%, med < 1.5%, high >= 1.5%) are
    correctly calibrated for higher-volatility products (BIP, crude) but tag
    100% of 5-min bars as `low` for lower-vol metals (GOL, SLR) where p99
    bar range sits just under 0.5%. Providing ``atr_pct_thresholds`` here
    tightens the bucket boundaries for that instrument so Phase 7 velocity
    calibration sees a non-degenerate regime distribution. Applies to both
    ``atr_pct_bucket`` (5-bar mean) and ``max_5m_pct_bucket`` (14-bar burst).
    """

    atr_pct_thresholds: tuple[float, float] | None = None

    @field_validator("atr_pct_thresholds")
    @classmethod
    def thresholds_ordered_and_positive(
        cls, v: tuple[float, float] | None
    ) -> tuple[float, float] | None:
        if v is None:
            return v
        low_max, med_max = v
        if low_max <= 0 or med_max <= 0:
            raise ValueError("atr_pct_thresholds values must be positive")
        if low_max >= med_max:
            raise ValueError(
                f"atr_pct_thresholds must satisfy low_max < med_max "
                f"(got low_max={low_max}, med_max={med_max})"
            )
        return v


class InstrumentConfig(BaseModel):
    """Configuration for a single futures instrument."""

    display_name: str
    tick_size: float
    tick_value: float  # dollar value per tick per contract
    default_tp_ticks: float  # default take-profit distance in ticks
    default_sl_ticks: float  # default stop-loss distance in ticks
    ratchet: RatchetParams
    regime: RegimeConfig | None = None
    session_hours: str | None = None  # e.g. "SUN-FRI 18:00-17:00 ET", null for 24/7
    # S1b (GUARDIAN-34): number of contracts to leave unmanaged at adoption.
    # managed_quantity = detected_qty - long_term_hold; GUARDIAN exits only
    # the managed slice. FIFO-fungibility warning: Coinbase FCM positions have
    # no sub-lot identity, so a later add-on after long_term_hold is active
    # will cause the exchange to FIFO-close the long-term contracts first when
    # GUARDIAN exits. PositionDetector emits a one-shot WARNING on add-on
    # detection when this is > 0.
    long_term_hold: int = 0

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

    @field_validator("long_term_hold")
    @classmethod
    def long_term_hold_non_negative(cls, v: int) -> int:
        if v < 0:
            raise ValueError("long_term_hold must be >= 0")
        return v


class TickLoggerConfig(BaseModel):
    """Read-only WebSocket tick observer settings (Phase 1 execution layer).

    Runs as a parallel task that does not feed decisions. Outputs JSONL to
    ``output_dir/{product_id}_{YYYY-MM-DD}.jsonl`` with one tick per line,
    rotating at UTC midnight. Feature-flagged OFF by default.
    """

    enabled: bool = False
    channels: list[str] = Field(default_factory=lambda: ["ticker"])
    product_ids: list[str] = Field(default_factory=list)
    output_dir: Path = Path("./data/tick_logs")
    reconnect_initial_backoff: float = 5.0
    reconnect_max_backoff: float = 60.0
    queue_maxsize: int = 10000
    stale_feed_warning_seconds: float = 60.0

    @field_validator("queue_maxsize")
    @classmethod
    def queue_maxsize_positive(cls, v: int) -> int:
        if v <= 0:
            raise ValueError("queue_maxsize must be positive")
        return v

    @field_validator("reconnect_initial_backoff", "reconnect_max_backoff")
    @classmethod
    def backoff_positive(cls, v: float) -> float:
        if v <= 0:
            raise ValueError("backoff values must be positive")
        return v

    @field_validator("stale_feed_warning_seconds")
    @classmethod
    def stale_seconds_positive(cls, v: float) -> float:
        if v <= 0:
            raise ValueError("stale_feed_warning_seconds must be positive")
        return v

    @field_validator("channels")
    @classmethod
    def channels_nonempty(cls, v: list[str]) -> list[str]:
        if not v:
            raise ValueError("channels must not be empty")
        allowed = {"ticker", "ticker_batch", "level2", "market_trades", "heartbeats"}
        for ch in v:
            if ch not in allowed:
                raise ValueError(f"unsupported WS channel: {ch} (allowed: {sorted(allowed)})")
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
    trade_journal_path: Path = Path("./coinbase_journal.jsonl")
    log_dir: Path = Path("./logs")

    # Health
    health_file: Path = Path("./coinbase_health.json")

    # Instruments (populated from coinbase_instruments.yaml)
    instruments: dict[str, InstrumentConfig] = Field(default_factory=dict)

    # Phase 1 read-only tick observer (feature-flagged off by default)
    tick_logger: TickLoggerConfig = Field(default_factory=TickLoggerConfig)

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
    tick_logger_yaml = yaml_data.get("tick_logger", {})

    # Load instruments
    instruments_path = instruments_path or DEFAULT_INSTRUMENTS_PATH
    instruments = _load_instruments(instruments_path)

    # Build TickLoggerConfig (YAML is optional; omitted keys use model defaults)
    tick_logger_kwargs = {}
    if "enabled" in tick_logger_yaml:
        tick_logger_kwargs["enabled"] = bool(tick_logger_yaml["enabled"])
    if "channels" in tick_logger_yaml:
        tick_logger_kwargs["channels"] = list(tick_logger_yaml["channels"])
    if "product_ids" in tick_logger_yaml:
        tick_logger_kwargs["product_ids"] = list(tick_logger_yaml["product_ids"])
    if "output_dir" in tick_logger_yaml:
        tick_logger_kwargs["output_dir"] = Path(tick_logger_yaml["output_dir"])
    if "reconnect_initial_backoff" in tick_logger_yaml:
        tick_logger_kwargs["reconnect_initial_backoff"] = float(
            tick_logger_yaml["reconnect_initial_backoff"]
        )
    if "reconnect_max_backoff" in tick_logger_yaml:
        tick_logger_kwargs["reconnect_max_backoff"] = float(
            tick_logger_yaml["reconnect_max_backoff"]
        )
    if "queue_maxsize" in tick_logger_yaml:
        tick_logger_kwargs["queue_maxsize"] = int(tick_logger_yaml["queue_maxsize"])
    if "stale_feed_warning_seconds" in tick_logger_yaml:
        tick_logger_kwargs["stale_feed_warning_seconds"] = float(
            tick_logger_yaml["stale_feed_warning_seconds"]
        )

    config = CoinbaseGuardianConfig(
        api=api,
        dry_run=dry_run,
        position_poll_interval=monitoring.get("position_poll_interval", 30.0),
        price_poll_interval=monitoring.get("price_poll_interval", 1.0),
        order_check_interval=monitoring.get("order_check_interval", 10.0),
        state_file=Path(persistence.get("state_file", "./coinbase_state.json")),
        trade_journal_path=Path(persistence.get("trade_journal", "./coinbase_journal.jsonl")),
        log_dir=Path(log_config.get("log_dir", "./logs")),
        health_file=Path(persistence.get("health_file", "./coinbase_health.json")),
        instruments=instruments,
        tick_logger=TickLoggerConfig(**tick_logger_kwargs),
    )

    logger.info(
        "Coinbase config loaded: dry_run=%s, instruments=%d, configured=%s",
        config.dry_run,
        len(config.instruments),
        config.api.is_configured,
    )

    return config
