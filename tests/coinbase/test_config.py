"""Tests for Coinbase GUARDIAN configuration."""

import os
import pytest
from pathlib import Path
from unittest.mock import patch

from guardian.coinbase.config import (
    CoinbaseApiConfig,
    CoinbaseGuardianConfig,
    InstrumentConfig,
    RatchetParams,
    RegimeConfig,
    _load_instruments,
    load_coinbase_config,
)


class TestRatchetParams:
    """Validation tests for ratchet parameters."""

    def test_valid_params(self, ratchet_params):
        assert ratchet_params.ratchet_step == 50
        assert ratchet_params.sl_trail_ratio == 0.6

    def test_sl_trail_ratio_too_high(self):
        with pytest.raises(ValueError, match="sl_trail_ratio"):
            RatchetParams(
                ratchet_step=50,
                sl_trail_ratio=1.5,
                breakeven_threshold=50,
                breakeven_buffer=5,
            )

    def test_sl_trail_ratio_zero(self):
        with pytest.raises(ValueError, match="sl_trail_ratio"):
            RatchetParams(
                ratchet_step=50,
                sl_trail_ratio=0.0,
                breakeven_threshold=50,
                breakeven_buffer=5,
            )

    def test_negative_ratchet_step(self):
        with pytest.raises(ValueError, match="ratchet_step"):
            RatchetParams(
                ratchet_step=-10,
                sl_trail_ratio=0.5,
                breakeven_threshold=50,
                breakeven_buffer=5,
            )

    def test_negative_breakeven_threshold(self):
        with pytest.raises(ValueError, match="breakeven_threshold"):
            RatchetParams(
                ratchet_step=50,
                sl_trail_ratio=0.5,
                breakeven_threshold=-1,
                breakeven_buffer=5,
            )

    def test_zero_max_ratchets(self):
        with pytest.raises(ValueError, match="max_ratchets"):
            RatchetParams(
                ratchet_step=50,
                sl_trail_ratio=0.5,
                breakeven_threshold=50,
                breakeven_buffer=5,
                max_ratchets=0,
            )

    def test_buffer_exceeds_threshold_rejected(self):
        """breakeven_buffer > breakeven_threshold causes stop placement beyond market price."""
        with pytest.raises(ValueError, match="breakeven_buffer"):
            RatchetParams(
                ratchet_step=50,
                sl_trail_ratio=0.6,
                breakeven_threshold=50,
                breakeven_buffer=60,
            )

    def test_buffer_equals_threshold_rejected(self):
        """breakeven_buffer == breakeven_threshold is also invalid (stop at exact trigger price)."""
        with pytest.raises(ValueError, match="breakeven_buffer"):
            RatchetParams(
                ratchet_step=50,
                sl_trail_ratio=0.6,
                breakeven_threshold=50,
                breakeven_buffer=50,
            )

    def test_buffer_below_threshold_accepted(self):
        """breakeven_buffer < breakeven_threshold is the valid configuration."""
        params = RatchetParams(
            ratchet_step=50,
            sl_trail_ratio=0.6,
            breakeven_threshold=80,
            breakeven_buffer=60,
        )
        assert params.breakeven_buffer == 60
        assert params.breakeven_threshold == 80

    def test_disaster_stop_multiplier_default(self):
        """Phase 3: disaster_stop_multiplier defaults to 1.5."""
        params = RatchetParams(
            ratchet_step=50,
            sl_trail_ratio=0.6,
            breakeven_threshold=50,
            breakeven_buffer=5,
        )
        assert params.disaster_stop_multiplier == 1.5

    def test_disaster_stop_multiplier_custom(self):
        """Phase 3: per-instrument override is accepted."""
        params = RatchetParams(
            ratchet_step=50,
            sl_trail_ratio=0.6,
            breakeven_threshold=50,
            breakeven_buffer=5,
            disaster_stop_multiplier=2.0,
        )
        assert params.disaster_stop_multiplier == 2.0

    def test_disaster_stop_multiplier_below_one_rejected(self):
        """Phase 3: multiplier < 1.0 would place disaster stop INSIDE the
        soft stop, defeating the safety-net role."""
        with pytest.raises(ValueError, match="disaster_stop_multiplier"):
            RatchetParams(
                ratchet_step=50,
                sl_trail_ratio=0.6,
                breakeven_threshold=50,
                breakeven_buffer=5,
                disaster_stop_multiplier=0.9,
            )

    def test_disaster_stop_multiplier_exactly_one_accepted(self):
        """Phase 3: multiplier == 1.0 places disaster stop at the same
        distance as the soft stop. Allowed (edge case, not recommended)."""
        params = RatchetParams(
            ratchet_step=50,
            sl_trail_ratio=0.6,
            breakeven_threshold=50,
            breakeven_buffer=5,
            disaster_stop_multiplier=1.0,
        )
        assert params.disaster_stop_multiplier == 1.0


class TestInstrumentConfig:
    """Validation tests for instrument configuration."""

    def test_valid_instrument(self, cl_instrument):
        assert cl_instrument.display_name == "Micro Crude Oil"
        assert cl_instrument.tick_size == 0.01

    def test_zero_tick_size(self, ratchet_params):
        with pytest.raises(ValueError, match="tick_size"):
            InstrumentConfig(
                display_name="Bad",
                tick_size=0.0,
                tick_value=1.0,
                default_tp_ticks=100,
                default_sl_ticks=50,
                ratchet=ratchet_params,
            )

    def test_negative_tick_value(self, ratchet_params):
        with pytest.raises(ValueError, match="tick_value"):
            InstrumentConfig(
                display_name="Bad",
                tick_size=0.01,
                tick_value=-1.0,
                default_tp_ticks=100,
                default_sl_ticks=50,
                ratchet=ratchet_params,
            )

    def test_long_term_hold_defaults_to_zero(self, cl_instrument):
        assert cl_instrument.long_term_hold == 0

    def test_long_term_hold_accepts_positive(self, ratchet_params):
        inst = InstrumentConfig(
            display_name="Test",
            tick_size=0.01,
            tick_value=1.0,
            default_tp_ticks=100,
            default_sl_ticks=50,
            ratchet=ratchet_params,
            long_term_hold=2,
        )
        assert inst.long_term_hold == 2

    def test_long_term_hold_rejects_negative(self, ratchet_params):
        with pytest.raises(ValueError, match="long_term_hold"):
            InstrumentConfig(
                display_name="Test",
                tick_size=0.01,
                tick_value=1.0,
                default_tp_ticks=100,
                default_sl_ticks=50,
                ratchet=ratchet_params,
                long_term_hold=-1,
            )


class TestRegimeConfig:
    """Validation tests for per-instrument regime threshold overrides (Phase 1.6)."""

    def test_none_thresholds_allowed(self):
        cfg = RegimeConfig()
        assert cfg.atr_pct_thresholds is None

    def test_valid_thresholds(self):
        cfg = RegimeConfig(atr_pct_thresholds=(0.15, 0.40))
        assert cfg.atr_pct_thresholds == (0.15, 0.40)

    def test_negative_threshold_rejected(self):
        with pytest.raises(ValueError, match="must be positive"):
            RegimeConfig(atr_pct_thresholds=(-0.1, 0.4))

    def test_zero_threshold_rejected(self):
        with pytest.raises(ValueError, match="must be positive"):
            RegimeConfig(atr_pct_thresholds=(0.0, 0.4))

    def test_low_greater_than_med_rejected(self):
        with pytest.raises(ValueError, match="low_max < med_max"):
            RegimeConfig(atr_pct_thresholds=(0.5, 0.3))

    def test_equal_thresholds_rejected(self):
        with pytest.raises(ValueError, match="low_max < med_max"):
            RegimeConfig(atr_pct_thresholds=(0.3, 0.3))

    def test_instrument_accepts_regime_override(self, ratchet_params):
        inst = InstrumentConfig(
            display_name="Test",
            tick_size=0.01,
            tick_value=1.0,
            default_tp_ticks=100,
            default_sl_ticks=50,
            ratchet=ratchet_params,
            regime=RegimeConfig(atr_pct_thresholds=(0.15, 0.40)),
        )
        assert inst.regime is not None
        assert inst.regime.atr_pct_thresholds == (0.15, 0.40)

    def test_instrument_regime_defaults_to_none(self, ratchet_params):
        inst = InstrumentConfig(
            display_name="Test",
            tick_size=0.01,
            tick_value=1.0,
            default_tp_ticks=100,
            default_sl_ticks=50,
            ratchet=ratchet_params,
        )
        assert inst.regime is None


class TestCoinbaseApiConfig:
    """Tests for API credential configuration."""

    def test_is_configured_with_credentials(self, coinbase_api_config):
        assert coinbase_api_config.is_configured is True

    def test_not_configured_empty(self):
        config = CoinbaseApiConfig()
        assert config.is_configured is False

    def test_not_configured_partial(self):
        config = CoinbaseApiConfig(api_key_name="something")
        assert config.is_configured is False

    def test_env_prefix(self):
        with patch.dict(
            os.environ,
            {
                "COINBASE_API_KEY_NAME": "org/key",
                "COINBASE_API_KEY_SECRET": "secret",
            },
        ):
            config = CoinbaseApiConfig()
            assert config.api_key_name == "org/key"
            assert config.api_key_secret == "secret"


class TestCoinbaseGuardianConfig:
    """Tests for top-level config."""

    def test_defaults(self):
        config = CoinbaseGuardianConfig()
        assert config.dry_run is False
        assert config.position_poll_interval == 30.0
        assert config.instruments == {}

    def test_negative_interval_rejected(self):
        with pytest.raises(ValueError, match="interval"):
            CoinbaseGuardianConfig(position_poll_interval=-1.0)


class TestLoadInstruments:
    """Tests for YAML instrument loading."""

    def test_load_valid_instruments(self, tmp_path):
        yaml_content = """
instruments:
  CL:
    display_name: "Crude Oil"
    tick_size: 0.01
    tick_value: 1.00
    default_tp_ticks: 150
    default_sl_ticks: 80
    ratchet:
      ratchet_step: 50
      sl_trail_ratio: 0.6
      breakeven_threshold: 50
      breakeven_buffer: 5
"""
        instruments_file = tmp_path / "instruments.yaml"
        instruments_file.write_text(yaml_content)

        result = _load_instruments(instruments_file)
        assert "CL" in result
        assert result["CL"].display_name == "Crude Oil"
        assert result["CL"].ratchet.ratchet_step == 50

    def test_load_missing_file(self, tmp_path):
        result = _load_instruments(tmp_path / "nonexistent.yaml")
        assert result == {}

    def test_load_invalid_instrument_skipped(self, tmp_path):
        yaml_content = """
instruments:
  GOOD:
    display_name: "Good"
    tick_size: 0.01
    tick_value: 1.00
    default_tp_ticks: 100
    default_sl_ticks: 50
    ratchet:
      ratchet_step: 50
      sl_trail_ratio: 0.6
      breakeven_threshold: 50
      breakeven_buffer: 5
  BAD:
    display_name: "Missing required fields"
"""
        instruments_file = tmp_path / "instruments.yaml"
        instruments_file.write_text(yaml_content)

        result = _load_instruments(instruments_file)
        assert "GOOD" in result
        assert "BAD" not in result


class TestLoadCoinbaseConfig:
    """Tests for full config loading."""

    def test_load_with_yaml(self, tmp_path):
        yaml_content = """
monitoring:
  position_poll_interval: 15.0
persistence:
  state_file: "./my_state.json"
"""
        config_file = tmp_path / "config.yaml"
        config_file.write_text(yaml_content)

        instruments_content = """
instruments:
  CL:
    display_name: "CL"
    tick_size: 0.01
    tick_value: 1.0
    default_tp_ticks: 100
    default_sl_ticks: 50
    ratchet:
      ratchet_step: 50
      sl_trail_ratio: 0.6
      breakeven_threshold: 50
      breakeven_buffer: 5
"""
        instruments_file = tmp_path / "instruments.yaml"
        instruments_file.write_text(instruments_content)

        config = load_coinbase_config(
            yaml_path=config_file,
            env_path=tmp_path / "nonexistent.env",
            instruments_path=instruments_file,
            dry_run=True,
        )

        assert config.dry_run is True
        assert config.position_poll_interval == 15.0
        assert config.state_file == Path("./my_state.json")
        assert "CL" in config.instruments

    def test_load_missing_yaml(self, tmp_path):
        config = load_coinbase_config(
            yaml_path=tmp_path / "nonexistent.yaml",
            env_path=tmp_path / "nonexistent.env",
            instruments_path=tmp_path / "nonexistent_instruments.yaml",
        )
        assert config.instruments == {}
        assert config.position_poll_interval == 30.0
