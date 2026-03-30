"""Shared fixtures for Coinbase GUARDIAN tests."""

import pytest
from pathlib import Path

from guardian.coinbase.config import (
    CoinbaseApiConfig,
    CoinbaseGuardianConfig,
    InstrumentConfig,
    RatchetParams,
)
from guardian.coinbase.models import RatchetBracket


@pytest.fixture
def ratchet_params() -> RatchetParams:
    """Default ratchet parameters for testing (crude oil style)."""
    return RatchetParams(
        ratchet_step=50,
        sl_trail_ratio=0.6,
        breakeven_threshold=50,
        breakeven_buffer=5,
        extend_tp=True,
        tp_extension_ratio=0.5,
        max_ratchets=10,
    )


@pytest.fixture
def cl_instrument(ratchet_params) -> InstrumentConfig:
    """Crude oil instrument config for testing."""
    return InstrumentConfig(
        display_name="Micro Crude Oil",
        tick_size=0.01,
        tick_value=1.00,
        default_tp_ticks=150,
        default_sl_ticks=80,
        ratchet=ratchet_params,
    )


@pytest.fixture
def coinbase_api_config() -> CoinbaseApiConfig:
    """API config with test credentials."""
    return CoinbaseApiConfig(
        api_key_name="organizations/test-org/apiKeys/test-key",
        api_key_secret="-----BEGIN EC PRIVATE KEY-----\ntest\n-----END EC PRIVATE KEY-----\n",
    )


@pytest.fixture
def coinbase_config(tmp_path, coinbase_api_config, cl_instrument) -> CoinbaseGuardianConfig:
    """Full Coinbase GUARDIAN config for testing."""
    return CoinbaseGuardianConfig(
        api=coinbase_api_config,
        dry_run=True,
        state_file=tmp_path / "test_state.json",
        trade_journal_path=tmp_path / "test_journal.json",
        log_dir=tmp_path / "logs",
        health_file=tmp_path / "test_health.json",
        instruments={"CL": cl_instrument},
    )


@pytest.fixture
def sample_bracket() -> RatchetBracket:
    """A sample long crude oil bracket for testing."""
    return RatchetBracket(
        product_id="CL-28MAR26-CDE",
        side="LONG",
        entry_price=68.00,
        quantity=1,
        tp_price=69.50,
        sl_price=67.20,
        status="monitoring",
        ratchet_step=50,
        sl_trail_ratio=0.6,
        breakeven_threshold=50,
        breakeven_buffer=5,
        extend_tp=True,
        tp_extension_ratio=0.5,
        max_ratchets=10,
        tick_size=0.01,
        tick_value=1.00,
        instrument_name="Micro Crude Oil",
        max_favorable_price=68.00,
        max_adverse_price=68.00,
        current_price=68.00,
    )


@pytest.fixture
def short_bracket() -> RatchetBracket:
    """A sample short crude oil bracket for testing."""
    return RatchetBracket(
        product_id="CL-28MAR26-CDE",
        side="SHORT",
        entry_price=68.00,
        quantity=1,
        tp_price=66.50,
        sl_price=68.80,
        status="monitoring",
        ratchet_step=50,
        sl_trail_ratio=0.6,
        breakeven_threshold=50,
        breakeven_buffer=5,
        extend_tp=True,
        tp_extension_ratio=0.5,
        max_ratchets=10,
        tick_size=0.01,
        tick_value=1.00,
        instrument_name="Micro Crude Oil",
        max_favorable_price=68.00,
        max_adverse_price=68.00,
        current_price=68.00,
    )
